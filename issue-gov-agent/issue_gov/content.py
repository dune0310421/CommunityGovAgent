"""Issue 正文标识。检查和超时关闭共用，避免两边各算一次。"""

import hashlib
import json

from common.errors import IssueProcessingError


def issue_content_hash(issue: dict) -> str:
    """计算标题和正文的内容标识，不把评论数或更新时间算作正文修改。

    Args:
        issue: AtomGit 返回的 Issue 对象，正文允许为 None。
    Returns:
        标题和正文的 SHA-256；字段无效时抛出可重试的 IssueProcessingError。
    """
    title, body = issue.get("title"), issue.get("body")
    if not isinstance(title, str) or (body is not None and not isinstance(body, str)):
        raise IssueProcessingError("Issue 标题或正文格式不正确")
    return hashlib.sha256(json.dumps([title, body or ""], ensure_ascii=False).encode()).hexdigest()
