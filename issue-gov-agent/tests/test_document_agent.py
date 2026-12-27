"""文档验证由 Claude Code 选择工具，执行命令只能进入 Docker。"""

import io
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from common.errors import ProcessingError
from issue_gov.analysis import run_validity
from issue_gov.checks.tools.validity import docker, run
from issue_gov.checks.tools.validity.comment import RESULT_SCHEMA, format_comment, parse_result
from issue_gov.checks.tools.validity.run import Budget, classify, decide

VALID = dict(verdict="valid", reason="示例路径与脚本实际目录不符。", reproduction="not_required",
             modules=["README.md"], impact="影响快速入门。", action={"type": "update_documentation", "content": "修正路径。"})
PROFILE = dict(image="demo:cpu", source="/trusted/repo", workdir="/case")
SNAPSHOT = dict(title="README 示例路径", body="内容", commit="a"*40)
DOC = dict(type="documentation", reason="文档错误")


def test_agent_only_receives_snapshot_and_returns_six_fields(tmp_path):
    with patch.object(run, "checkout", return_value=("a"*40, "commit")), \
            patch.object(run, "ask", return_value=VALID) as ask:
        result = decide(SNAPSHOT, PROFILE, DOC, budget=Budget(), model="glm-5.3", base_url="https://example.invalid",
                        agent_api_key="secret", evidence_root=tmp_path)
    assert result == VALID
    assert ask.call_args.args[1] == dict(SNAPSHOT, type="documentation", repository=None, revision_basis="commit")
    assert "secret" not in next(tmp_path.glob("*/session.json")).read_text()


def test_only_selected_revision_is_visible(tmp_path):
    src, repo = tmp_path / "src", tmp_path / "repo"
    src.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=test", "-c", "user.email=a@b.org", *args], cwd=src)

    git("init", "-q")
    (src / "README").write_text("original")
    (src / "link").symlink_to("/etc/passwd")
    git("add", ".")
    git("commit", "-qm", "base")
    commit = git("rev-parse", "HEAD").decode().strip()
    (src / "README").write_text("dirty")
    git("add", ".")
    ref, basis = run.checkout({"commit": commit}, {"source": str(src)}, repo, Budget())
    assert (ref, basis) == (commit, "commit")
    assert (repo / "README").read_text() == "original"
    assert (repo / "link").read_text() == "/etc/passwd" and not (repo / "link").is_symlink()
    assert not (repo / ".git").exists()
    assert git("show", ":README") == b"dirty"


def test_docker_is_lazy_offline_and_shared(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def start(args, **options):
        (tmp_path / "container").write_text("cid")

    with patch.object(docker.subprocess, "run", side_effect=start) as launch, \
            patch.object(docker.subprocess, "Popen") as execute:
        execute.return_value.__enter__.return_value.stdout = io.BytesIO(b"hello")
        docker.respond("tools/list", {})
        launch.assert_not_called()
        for command, script in (("pwd", ""), ("echo hello", "/opt/setup.sh")):
            execute.return_value.__enter__.return_value.stdout.seek(0)
            docker.docker(command, str(repo), "demo:cpu", "/case", script)
            args = execute.call_args.args[0]
            assert args[args.index("bash") + 1] == "-c"
            assert ("/opt/setup.sh" in args) == bool(script)
            assert args[:3] == ["docker", "exec", "cid"] and args[-1] == command
    launch.assert_called_once()
    args = launch.call_args.args[0]
    assert f"{repo}:/case:ro" in args and "--network=none" in args and "--read-only" in args and "--pull=missing" in args
    assert not args[args.index("--user")+1].startswith("0:")
    assert "docker.sock" not in str(args) and "ANTHROPIC" not in str(args)


@pytest.mark.parametrize("state", ["not_required", "reproduced", "not_reproduced"])
def test_native_tools_without_host_shell(tmp_path, state):
    repo = tmp_path / "repo"
    repo.mkdir()
    result = dict(VALID, reproduction=state)
    events = [{"message": {"content": [{"type": "tool_use", "name": "WebFetch", "input": {}, "id": "t"}]}},
              {"message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "404"}]}},
              {"type": "result", "subtype": "success", "structured_output": result, "result": "ignored"}]
    with patch.object(run, "run_claude", return_value=(0, "\n".join(map(json.dumps, events)), "")) as cc, \
            patch.object(run.subprocess, "run", side_effect=AssertionError):
        assert run.ask(repo, {}, PROFILE, tmp_path, "m", "u", "k", timeout=20) == result
    args = cc.call_args.kwargs["options"]
    assert args[args.index("--tools")+1] == "Read,Glob,Grep,WebFetch"
    assert json.loads(args[args.index("--json-schema")+1]) == RESULT_SCHEMA
    assert "--restricted" in args and "--bare" not in args and "Bash" not in str(args)
    assert "mcp__verify__docker" in args[args.index("--allowedTools")+1]


def test_agent_error_records_only_diagnostic_fields(tmp_path):
    event = dict(type="result", is_error=True, subtype="error_max_turns", num_turns=25,
                 result="Stream ended unexpectedly for user@example.org", errors=["Authorization: Bearer abc123"])
    stderr = "HTTP 429 https://example.invalid/?token=secret"
    with patch.object(run, "run_claude", return_value=(1, json.dumps(event), stderr)), pytest.raises(ProcessingError):
        run.ask(tmp_path / "repo", {}, PROFILE, tmp_path, "m", "u", "secret", timeout=20)
    info = json.loads((tmp_path / "error.json").read_text())
    summary = info.pop("summary")
    assert info == dict(failure="agent", exit_code=1, subtype="error_max_turns", num_turns=25)
    assert "Stream ended unexpectedly" in summary and "HTTP 429" in summary
    assert not any(value in summary for value in ("abc123", "example", "secret"))


def test_agent_only_logs_tools_and_result(tmp_path):
    events = [
        {"type": "system", "message": "status"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "internal"},
            {"type": "tool_use", "id": "t", "name": "mcp__verify__docker", "input": {"command": "pwd"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "/case"}]}},
        {"type": "result", "subtype": "success", "structured_output": VALID, "result": "ignored"},
    ]
    response, tools = run.read_events(io.StringIO("\n".join(map(json.dumps, events))), tmp_path)
    assert tools == {"mcp__verify__docker"} and response == VALID
    assert json.loads((tmp_path/"tools.jsonl").read_text()) == {
        "tool": "mcp__verify__docker", "args": {"command": "pwd"}, "output": "/case", "error": False}


def test_structured_result_needs_independent_evidence(tmp_path):
    events = [
        {"message": {"content": [{"type": "tool_use", "name": "StructuredOutput", "id": "s", "input": VALID}]}},
        {"message": {"content": [{"type": "tool_result", "tool_use_id": "s", "content": "ok"}]}},
        {"type": "result", "subtype": "success", "structured_output": VALID},
    ]
    with patch.object(run, "run_claude", return_value=(0, "\n".join(map(json.dumps, events)), "")), \
            pytest.raises(ProcessingError):
        run.ask(tmp_path / "repo", {}, PROFILE, tmp_path, "m", "u", "k", timeout=20)
    assert not (tmp_path / "tools.jsonl").read_text()


def test_only_structured_output_can_be_used(tmp_path):
    events = [{"type": "result", "subtype": "success", "result": json.dumps(VALID)}]
    answer, _ = run.read_events(map(json.dumps, events), tmp_path)
    assert answer is None
    with pytest.raises(ProcessingError):
        parse_result(answer)
    assert set(RESULT_SCHEMA["required"]) == set(VALID)
    assert not RESULT_SCHEMA["additionalProperties"]
    assert set(RESULT_SCHEMA["properties"]["action"]["required"]) == {"type", "content"}
    result = dict(VALID, reason="README 漏写 `--flag`，示例带引号和换行。", modules=[], impact="")
    assert parse_result(result) == result


@pytest.mark.parametrize("change", [{"verdict": "unknown"}, {"reproduction": "unknown"},
                                    {"modules": "README.md"}, {"impact": None}, {"action": {"type": "close"}}])
def test_bad_response_cannot_be_published(change):
    with pytest.raises(ProcessingError):
        parse_result({**VALID, **change})


def test_malformed_output_never_executes_host_commands(tmp_path):
    with patch.object(run, "checkout", return_value=("a"*40, "commit")), \
            patch.object(run, "ask", side_effect=ProcessingError("无效结果", failure="invalid_output")), \
            patch.object(run, "run_claude", side_effect=AssertionError):
        result = decide(SNAPSHOT, PROFILE, DOC, budget=Budget(), model="glm-5.3", base_url="https://example.invalid",
                        agent_api_key="secret", evidence_root=tmp_path)
    assert result["action"]["type"] == "manual_review"
    assert result["reproduction"] == "blocked"


def test_cla_policy_can_be_explained_without_asking_for_personal_data():
    action = {"type": "comment", "content": "请查看 CLA 签署与邮箱一致性说明。"}
    result = dict(VALID, verdict="invalid", action=action)
    assert parse_result(result) == result
    with pytest.raises(ProcessingError):
        parse_result(dict(VALID, action={"type": "request_info", "content": "请提供个人邮箱。"}))


def test_email_is_masked_only_in_public_comment():
    action = {"type": "comment", "content": "git clone git@example.org:org/repo.git"}
    result = dict(VALID, reason="git@example.org:org/repo.git 联系 user@example.org", action=action)
    assert parse_result(result) == result
    comment = format_comment(result).replace("\u200b", "")
    assert "git@example.org:org/repo.git" in comment and "user@example.org" not in comment


def test_missing_snapshot_never_runs_local_verification(tmp_path):
    with patch.object(run, "run_claude", side_effect=AssertionError), patch.object(run, "checkout", side_effect=OSError):
        result = decide(SNAPSHOT, PROFILE, DOC, budget=Budget(), model="glm-5.3", base_url="https://example.invalid",
                        agent_api_key="k", evidence_root=tmp_path)
    assert set(result) == set(VALID)
    assert result["reproduction"] == "blocked"
    assert result["action"]["type"] == "manual_review"


def test_document_comment_is_escaped_and_excludes_internal_actions():
    result = dict(VALID, reason="<!-- @all --> $demo$")
    comment = format_comment(result)
    assert "README.md" in comment and "影响快速入门" in comment
    assert "<!--" not in comment and "@all" not in comment and "$" not in comment
    assert "修正路径" not in comment


def test_document_classification_drops_execution_plan():
    classification = {"type": "documentation", "reason": "修订示例"}
    raw = dict(classification, plan={"command": "ignored"}, preliminary={"verdict": "invalid", "reason": "猜测"})
    with patch("issue_gov.checks.tools.validity.run.invoke_model", return_value=raw):
        assert classify("修订 README", "文档用法不符", agent_api_key="k", model="m", base_url="u") == classification


def test_document_queue_passes_agent_fields_to_comment():
    config = SimpleNamespace(agent_api_key="k", llm_model="m", llm_base_url="u", llm_failover=False,
                             llm_key_retries=1, llm_key_retry_interval=0)
    saved = dict(summary={"label_verdict": "passed"}, comment="规范性检查通过")
    issue = dict(title="修订 README", body="文档用法不符", repository="demo/r", number=1)
    profile = dict(image="demo:local", workdir="/case", source="/trusted/repo")
    output = dict(verdict="valid", reason="README 示例路径错误。", reproduction="not_required",
                  modules=["README.md"], impact="", action={"type": "update_documentation", "content": "更正路径"})
    with patch("issue_gov.checks.tools.validity.run.invoke_model",
               return_value=dict(type="documentation", reason="修订示例")), \
            patch.object(run, "verify_document", return_value=output) as agent:
        result = run_validity(issue, saved, profile, config, "demo/r", 1)
    agent.assert_called_once()
    assert result["summary"]["validity"] == output
    assert output["reason"] in result["comment"]
