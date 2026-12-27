"""规范性检查通过后识别 Issue 类型，文档反馈交给 Claude Code 验证。"""

import json
import re
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from time import monotonic, time

from common.errors import ProcessingError
from issue_gov.checks.base import VALIDITY
from issue_gov.checks.tools.compliance.recommend import LLM_TIMEOUT, _is_auth_failure, invoke_model, run_claude
from issue_gov.paths import config_dir, runtime_dir
from issue_gov.verdict import CHECK_PASSED_LABEL, verdict_labels
from .comment import RESULT_SCHEMA, blocked_document, parse_result
from .revision import checkout

TOTAL_SECONDS = 600
TYPE_LABELS = {"bug": "缺陷", "enhancement": "功能需求", "documentation": "文档",
               "installation": "安装", "question": "使用咨询", "spam": "无实质内容"}


class ReservationError(ProcessingError):
    """任务已被其他工作进程接管。"""


class Budget:
    """分类和验证共享截止时间、三个会话名额和一次重试。"""

    def __init__(self, expires_at=None, *, calls=0, retried=False, reserve=None):
        self.deadline = monotonic() + min(TOTAL_SECONDS, expires_at - time() if expires_at is not None else TOTAL_SECONDS)
        self.calls = calls
        self.retried = retried
        self.reserve = reserve
        self.key_index = 0
        self.events = []

    def remaining(self, *, final=True):
        # 预留 10 秒清理容器，分类时再留 70 秒给文档验证。
        return max(0, self.deadline - monotonic() - (10 if final else 80))

    def model(self, stage, operation, key, keys, retries):
        keys = keys or (key,)
        classifying = stage == "classify"
        retry = False
        while self.calls < (2 if classifying else 3):
            timeout = self.remaining(final=not classifying)
            if not timeout:
                break
            if self.reserve:
                try:
                    self.reserve(self.calls + 1, self.retried or retry)
                except ProcessingError as exc:
                    raise ReservationError(str(exc)) from exc
            self.calls += 1
            self.retried |= retry
            start = monotonic()
            event = dict(stage=stage, call=self.calls, retry=retry, outcome="ok")
            try:
                return operation(keys[self.key_index], timeout=timeout)
            except ProcessingError as exc:
                event["outcome"] = exc.failure or "error"
                if exc.failure == "auth":
                    if self.key_index + 1 >= len(keys):
                        raise ProcessingError("模型鉴权失败", retryable=False, keys_exhausted=True, failure="auth") from None
                    self.key_index += 1
                elif not retries or exc.failure not in ("timeout", "invalid_output"):
                    raise
                if self.retried:
                    raise
                retry = True
            finally:
                self.events.append(dict(event, seconds=round(monotonic() - start, 4)))
        raise ProcessingError("有效性任务已达时间或调用上限", failure="timeout")


def _config(name):
    return config_dir() / "checks" / "validity" / name


def repository_profile(repository):
    try:
        profiles = json.loads(_config("profiles.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ProcessingError("无法读取 profiles.json", retryable=False) from None
    if not isinstance(profiles, dict):
        raise ProcessingError("profiles.json 需要按仓库全名配置", retryable=False)
    profile = profiles.get(repository)
    if profile is not None and not isinstance(profile, dict):
        raise ProcessingError("有效性验证配置格式错误", retryable=False)
    return profile


def repository_context(name, profile):
    profile = profile or {}
    name = name or profile.get("repository", "")
    if not isinstance(name, str):
        raise ValueError("repository 需要是仓库全名")
    description = profile.get("description", "")
    if not isinstance(description, str):
        raise ValueError("description 需要是仓库职责简介")
    return {"name": name.strip(), "description": description.strip()}


def classify(title, body, *, agent_api_key, model, base_url, assessment=None, repository=None, timeout=LLM_TIMEOUT):
    """只向分类会话传入 Issue、仓库职责和已确认或推荐的模板。"""
    fit = (assessment or {}).get("template_fit")
    name = (assessment or {}).get("template")
    template = name.strip() if fit in ("correct", "wrong") and isinstance(name, str) else None
    if fit == "correct" and template:
        title = re.sub(r"^\s*\[" + re.escape(template) + r"\]\s*[:：]?\s*", "", title, count=1)
    payload = dict(title=title, body=body or "", repository=repository,
                   compliance=dict(template=template, template_fit=fit if template else None))
    result = invoke_model(_config("classify.md").read_text(encoding="utf-8"), json.dumps(payload, ensure_ascii=False),
                          agent_api_key, model, base_url, max_turns="1", purpose="Issue 类型识别", timeout=timeout)
    if not isinstance(result, dict):
        raise ProcessingError("分类结果应为对象", failure="invalid_output")
    kind, reason = result.get("type"), result.get("reason")
    if not isinstance(kind, str) or kind not in TYPE_LABELS or not isinstance(reason, str) or not reason.strip():
        raise ProcessingError("Issue 类型或分类理由无效", failure="invalid_output")
    return {"type": kind, "reason": reason.strip()}


def _record_error(directory, exc, code, event, stderr, token):
    # 只摘录错误信息，不把正常回答或工具内容写进错误日志。
    parts = [event.get("error"), event.get("errors"), event.get("result") if event.get("is_error") else None, stderr]
    detail = "\n".join(str(part) for part in parts if part)
    if token:
        detail = detail.replace(token, "***")
    detail = re.sub(r"https?://\S+|[\w.+-]{1,128}@[\w.-]+|(?:bearer|basic)\s+\S+"
                    r"""|(?:authorization|api[_-]?key|token|password|secret|cookie)["']?\s*[:=]\s*[^\n,}]+"""
                    r"|\bsk-[\w-]+|[\w-]{32,}|(?:/[\w.-]+){2,}", "***", detail, flags=re.I)
    subtype = event.get("subtype")
    if subtype not in ("error_max_turns", "error_max_budget_usd", "error_max_structured_output_retries",
                       "error_during_execution"):
        subtype = None
    turns = event.get("num_turns")
    info = dict(failure=exc.failure, exit_code=code, subtype=subtype, num_turns=turns if isinstance(turns, int) else None,
                summary=" ".join(detail.split())[:240] or subtype or str(exc))
    (directory / "error.json").write_text(json.dumps(info), encoding="utf-8")


def ask(repo, payload, profile, directory, model, base_url, token, *, timeout):
    prompt = _config("verify.md").read_text(encoding="utf-8")
    script = Path(__file__).resolve().with_name("docker.py")
    args = ["-I", "-S", str(script), str(repo), profile["image"], profile["workdir"], profile.get("env_script", "")]
    config = {"mcpServers": {"verify": {"command": sys.executable, "args": args}}}
    prompt += f"\nRead 的仓库根目录为 {repo}，快照不含 .git。Docker 内的仓库根目录为 {profile['workdir']}。"
    tools = "Read,Glob,Grep,WebFetch"
    options = ["--restricted", "--disable-slash-commands", "--verbose", "--output-format", "stream-json",
               "--strict-mcp-config", "--setting-sources", "", "--mcp-config", json.dumps(config),
               "--tools", tools, "--allowedTools", tools + ",mcp__verify__docker,StructuredOutput",
               "--json-schema", json.dumps(RESULT_SCHEMA), "--permission-mode", "dontAsk",
               "--settings", '{"disableAllHooks":true,"claudeMdExcludes":["**/CLAUDE.md","**/.claude/rules/**"]}']
    code, stderr, status = None, "", {}
    try:
        code, output, stderr = run_claude(prompt, json.dumps(payload, ensure_ascii=False), token or "",
                                          model or "", base_url or "", cwd=repo, options=options,
                                          max_turns="24", purpose="文档验证", timeout=timeout)
        answer, tools = read_events(output.splitlines(), directory, status)
        if code or not tools:
            raise ProcessingError("文档 Agent 未返回有取证记录的结论", failure="agent")
        return parse_result(answer)
    except ProcessingError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            stderr = exc.__cause__.stderr or ""
            read_events((exc.__cause__.output or b"").splitlines(), directory, status)
        _record_error(directory, exc, code, status, stderr, token)
        raise
    finally:
        cid = repo.parent / "container"
        if cid.exists() and (container := cid.read_text().strip()):
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(["docker", "rm", "-f", container], timeout=8, capture_output=True)


def read_events(stream, directory, status=None):
    answer, calls, tools = None, {}, set()
    with (directory / "tools.jsonl").open("w", encoding="utf-8") as log:
        for row in stream:
            try:
                event = json.loads(row)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if status is not None and event.get("error"):
                status["error"] = event["error"]
            if event.get("type") == "result":
                if status is not None:
                    status.update(event)
                if event.get("is_error") and _is_auth_failure(str(event.get("result"))):
                    raise ProcessingError("文档 Agent 鉴权失败", failure="auth")
                if event.get("subtype") == "success" and not event.get("is_error"):
                    answer = event.get("structured_output")
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            for item in message.get("content", []):
                match item:
                    case {"type": "tool_use", "id": key, "name": name, "input": args} if name != "StructuredOutput":
                        calls[key] = {"tool": name, "args": args}
                    case {"type": "tool_result", "tool_use_id": key} if key in calls:
                        record = calls.pop(key)
                        record.update(output=item.get("content"), error=item.get("is_error", False))
                        if not record["error"]:
                            tools.add(record["tool"])
                        log.write(json.dumps(record, ensure_ascii=False) + "\n")
    return answer, tools


def validate_profile(profile):
    if (not all(isinstance(profile.get(k), str) and profile[k] for k in ("source", "workdir", "image"))
            or not re.fullmatch(r"/[\w/-]+", profile["workdir"])
            or not isinstance(profile.get("branch", "main"), str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]*", profile["image"])
            or not isinstance(profile.get("env_script", ""), str)):
        raise ValueError("需要配置本地仓库、镜像和工作目录")


def verify_document(snapshot, profile, *, budget, agent_api_key, model, base_url, agent_api_keys=None, evidence_root=None):
    """文档验证只使用受信任的仓库配置。"""
    validate_profile(profile)
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        ref, basis = checkout(snapshot, profile, repo, budget)
        payload = {k: snapshot.get(k) for k in ("repository", "title", "body")}
        payload.update(type=snapshot["type"], commit=ref, revision_basis=snapshot.get("revision_basis") or basis)
        root = Path(evidence_root or runtime_dir() / "validity")
        root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(dir=root))
        meta = dict(commit=ref, image=profile["image"], model=model)
        (directory / "session.json").write_text(json.dumps(meta), encoding="utf-8")

        def invoke(token, *, timeout):
            return ask(repo, payload, profile, directory, model, base_url, token, timeout=timeout)

        return budget.model("document_agent", invoke, agent_api_key, agent_api_keys, 0)


def decide(snapshot, profile, classification, **options):
    if classification.get("type") != "documentation" or profile is None:
        return classification
    try:
        return verify_document(dict(snapshot, type=classification["type"]), profile, **options)
    except ReservationError:
        raise
    except ProcessingError as exc:
        if exc.keys_exhausted:
            raise
        reason = {"revision": "无法加载反馈所指版本，请核对本地仓库和目标提交。",
                  "invalid_output": "未获得格式完整的文档核查结论，请人工核对取证记录。",
                  "timeout": "文档验证未在限时内完成，请人工核对已有记录。"}
        return blocked_document(reason.get(exc.failure, "文档验证未完成，请人工核对取证记录。"))
    except (OSError, ValueError):
        return blocked_document("无法准备文档验证环境，请核对仓库配置和目标版本。")


def analyze(issue, profile, *, agent_api_key, model, base_url, agent_api_keys=None, retries=1,
            budget=None, evidence_root=None):
    title, body, assessment = issue.get("title"), issue.get("body"), issue.get("assessment")
    if not isinstance(title, str) or (body is not None and not isinstance(body, str)):
        raise ValueError("Issue 标题和正文必须是文本")
    if assessment is not None and not isinstance(assessment, dict):
        raise ValueError("assessment 必须是对象")
    if not title.strip() and not (body or "").strip():
        return {"type": "spam", "reason": "标题和正文均为空"}
    budget = budget or Budget()
    repository = repository_context(issue.get("repository"), profile)

    def identify(token, *, timeout):
        return classify(title, body, assessment=assessment, repository=repository,
                        agent_api_key=token, model=model, base_url=base_url, timeout=timeout)

    try:
        classification = budget.model("classify", identify, agent_api_key, agent_api_keys, retries)
    except ProcessingError as exc:
        if isinstance(exc, ReservationError) or exc.keys_exhausted:
            raise
        return {"status": "blocked", "reason": "类型识别未完成"}
    return decide(dict(issue, repository=repository), profile, classification, budget=budget, model=model,
                  agent_api_key=agent_api_key, agent_api_keys=agent_api_keys, base_url=base_url, evidence_root=evidence_root)


class ValidityTool:
    kind = VALIDITY

    def run(self, context, parameters):
        if parameters:
            raise ProcessingError("有效性分析暂不接受参数", retryable=False)
        summary = context.compliance_summary or {}
        labels = verdict_labels(summary)
        if not labels or labels[0] != CHECK_PASSED_LABEL:
            return {"status": "skipped_compliance"}
        issue = dict(title=context.title, body=context.body, created_at=context.created_at,
                     repository=context.repository, assessment=summary.get("assessment"))
        budget = Budget(context.validity_expires_at, **(context.validity_budget or {}))
        return analyze(issue, context.validity_profile, budget=budget, agent_api_key=context.agent_api_key,
                       model=context.model, base_url=context.base_url, agent_api_keys=context.agent_api_keys,
                       retries=context.llm_key_retries)
