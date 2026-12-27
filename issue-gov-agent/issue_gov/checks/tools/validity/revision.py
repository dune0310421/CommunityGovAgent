"""从 Issue 明确标注的本仓源码基线选择本地提交。"""

import os
import re
import subprocess
from datetime import datetime

from common.errors import ProcessingError

_HASH = r"[0-9a-f]{7,64}"
_TAG = r"v?\d+(?:\.\d+){1,3}(?:[-+][a-z0-9][a-z0-9.-]*)?"
_REF = rf"({_HASH}|{_TAG})(?![a-z0-9_./+~^-])"
_LINK = re.compile(
    rf"https?://(?:atomgit\.com|gitcode\.com|github\.com)/([\w.-]+/[\w.-]+)/(?:tree|blob)/({_HASH})(?=/|[?#)\s]|$)",
    re.I,
)
_EXAMPLE = re.compile(r"例如|示例值|填写示例|请填写|占位|e\.g\.|for example|placeholder", re.I)


def _baseline(body, repository):
    """只读明确的基线字段、本仓引用和固定源码链接，忽略命令、示例及修复提交。"""
    # 合并反馈中的子问题可各自引用不同的文件版本，不能把一个文件的链接推广到整单。
    parts = re.split(r"(?im)^#{1,6}\s*(?:子问题|子项|sub[ -]?issue)\s*#?\d+.*$", body)
    if len(parts) > 2:
        explicit = _baseline(parts[0], repository)
        children = {_baseline(part, repository) for part in parts[1:]}
        if explicit and children <= {None, explicit}:
            return explicit
        return children.pop() if len(children) == 1 and not explicit else None
    name = repository.rsplit("/", 1)[-1]
    local = rf"(?<![a-z0-9_./-])(?:{re.escape(repository)}|{re.escape(name)})(?![a-z0-9./-])" if name else r"(?!)"
    branch = r"(?:(?:upstream|origin)/)?(?:main|master)"
    field = r"(?:基线|基准版本|baseline|source_commit|commit(?:\s+id)?|提交(?:哈希|号)?|tag|标签)"
    # 只接受行首字段和带仓库名的描述，避免把“由 commit ... 修复”等历史叙述当作基线。
    pattern = re.compile(
        rf"(?:^|(?:^|[。！？])在\s*(?={branch}[（(])|{local}@|{local}[_\s:：，,（(]*|\.\w{{1,10}}(?::\d+(?:-\d+)?)?[（(])"
        rf"(?:(?:本仓库?|仓库|源码|代码|版本|基于)\s*[:：]?\s*)?"
        rf"(?:{field}\s*[为是:：=]?\s*)?"
        rf"(?:{branch}(?:\s*分支)?\s*[的@（(:,，：]?\s*)?"
        rf"(?:{field}\s*[:：=]?\s*)?{_REF}", re.I)
    refs = set()
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.S)
    declared = None
    fenced = None
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith(("~~~", "```")):
            if not fenced:
                fenced = line[:3]
            elif line.startswith(fenced):
                fenced = None
            continue
        if fenced or _EXAMPLE.search(line):
            continue
        for link in _LINK.finditer(line):
            if link[1].casefold() == repository.casefold():
                refs.add(link[2].lower())
        text = re.sub(r"https?://\S+", "", line).strip(" -*#>").replace("`", "")
        text = " ".join(text.split())
        if repo := re.fullmatch(r"repository\s*[:：]\s*([\w.-]+/[\w.-]+)", text, re.I):
            declared = repo[1].casefold()
        if declared and declared != repository.casefold() and re.match("source_commit", text, re.I):
            continue
        for match in pattern.finditer(text):
            prefix = match[0][:-len(match[1])]
            pinned = prefix.endswith("@") and re.fullmatch(_HASH, match[1], re.I)
            if not pinned and not re.search(rf"{field}|{branch}", prefix, re.I):
                continue
            if re.search(r"原型|已删除|修复提交|对照组", text[:match.start()]):
                continue
            if re.match(r"\s*(?:[,，、/]|或|和|与|and|or|vs\.?)\s*(?:(?:commit|tag|提交)[:： ]*)?" + _REF,
                        text[match.end():], re.I):
                return None
            value = match[1]
            refs.add(value.lower() if re.fullmatch(_HASH, value, re.I) else value)
    if not refs:
        return None
    longest = max(refs, key=len)
    if len(refs) == 1 or all(re.fullmatch(_HASH, ref) and longest.startswith(ref) for ref in refs):
        return longest
    return None


def select_revision(snapshot, profile):
    """优先使用指定版本，再取正文明确的本仓基线，最后按提单时间选提交。"""
    version, commit = snapshot.get("version"), snapshot.get("commit")
    if not version and not commit:
        repo = snapshot.get("repository") or {}
        name = repo.get("name") if isinstance(repo, dict) else repo
        ref = _baseline(snapshot.get("body") or "", profile.get("repository") or name or "")
        if ref and re.fullmatch(_HASH, ref):
            commit = ref
        else:
            version = ref
    if version:
        if not isinstance(version, str) or not re.fullmatch(r"[\w][\w./+-]{0,127}", version):
            raise ValueError("发布标签无效")
        return "version", ["rev-parse", "--verify", f"refs/tags/{version}^{{commit}}"]
    if commit:
        if not isinstance(commit, str) or not re.fullmatch(_HASH, commit, re.I):
            raise ValueError("提交哈希无效")
        return "commit", ["rev-parse", "--verify", f"{commit}^{{commit}}"]
    branch = "refs/heads/" + profile.get("branch", "main")
    created = snapshot.get("created_at")
    if not created:
        return "snapshot", ["rev-parse", "--verify", f"{branch}^{{commit}}"]
    if not isinstance(created, str):
        raise ValueError("created_at 需要是时间字符串")
    date = datetime.fromisoformat(created)
    if date.tzinfo is None:
        raise ValueError("created_at 需要包含时区")
    return "inferred", ["rev-list", "--first-parent", "-1", "--before=" + date.isoformat(), branch, "--"]


def checkout(snapshot, profile, repo, budget):
    """用独立索引导出指定提交，将符号链接视为文本，不带工作区改动和 Git 配置。"""
    env = dict(PATH=os.environ["PATH"], GIT_INDEX_FILE=str(repo.parent / "index"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")

    def git(*args):
        cmd = ["git", "-C", profile["source"], "-c", "core.symlinks=false", "-c", "core.fsmonitor=false", *args]
        return subprocess.run(cmd, check=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=min(60, budget.remaining())).stdout.decode().strip()

    basis, selector = select_revision(snapshot, profile)
    try:
        ref = git(*selector)
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", ref):
            raise ValueError("目标提交不存在")
        if basis == "commit" and not ref.startswith(selector[-1].split("^")[0].lower()):
            raise ValueError("目标提交不匹配")
        repo.mkdir()
        git("read-tree", ref)
        git("checkout-index", "--all", f"--prefix={repo}/")
        return ref, basis
    except (OSError, subprocess.SubprocessError):
        raise ProcessingError("无法导出目标提交", failure="revision") from None
