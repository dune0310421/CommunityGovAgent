"""文档验证的六字段结果和公开评论。"""

import re

from common.errors import ProcessingError
from issue_gov.checks.tools.compliance.comment import _escape_comment_text

VERDICTS = {"valid": "有效", "invalid": "无效"}
_ADDRESS = re.compile(r"\b(?!git@[\w.-]+:)[\w.+-]+@[\w.-]+\.\w+")
_PRIVATE = re.compile(
    r"邮\s*(?:箱|件地址)|电邮|e[- ]?mail|账号名|帐号名|用户名|user\s*name|"
    r"(?:提供|填写|告知|贴出|发送|补充|提交|分享|列出|provide|share).{0,48}"
    r"(?:账[号户]|帐号|account|登录名|密码|密钥|口令|令牌|password|token)", re.I)


def _object(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


RESULT_SCHEMA = _object(
    verdict=dict(type="string", enum=list(VERDICTS)),
    reason=dict(type="string", pattern=r"\S"),
    reproduction=dict(type="string", enum=["not_required", "reproduced", "not_reproduced",
                                           "blocked", "awaiting_approval", "needs_info"]),
    modules=dict(type="array", items=dict(type="string")),
    impact=dict(type="string"),
    action=_object(
        type=dict(type="string", enum=["comment", "update_documentation", "request_info",
                                       "request_verification", "manual_review"]),
        content=dict(type="string", pattern=r"\S"),
    ),
)


def parse_result(result):
    """核对结构化结果和可公开的信息。"""
    if not isinstance(result, dict) or set(result) != set(RESULT_SCHEMA["required"]):
        raise ProcessingError("文档 Agent 未提交完整的结构化结果", failure="invalid_output")
    action, state = result["action"], result["reproduction"]
    fields = RESULT_SCHEMA["properties"]
    if (result["verdict"] not in fields["verdict"]["enum"] or state not in fields["reproduction"]["enum"]
            or not isinstance(result["reason"], str) or not result["reason"].strip()
            or not isinstance(result["impact"], str) or not isinstance(result["modules"], list)
            or not all(isinstance(path, str) for path in result["modules"])
            or not isinstance(action, dict) or set(action) != {"type", "content"}
            or action["type"] not in fields["action"]["properties"]["type"]["enum"]
            or not isinstance(action["content"], str) or not action["content"].strip()
            or (action["type"] == "request_info" and _PRIVATE.search(action["content"]))):
        raise ProcessingError("文档结论或复现记录无效", failure="invalid_output")
    if state == "blocked":
        action["type"] = "manual_review"
    if state == "awaiting_approval":
        action["type"] = "request_verification"
    return result


def blocked_document(reason):
    return dict(verdict="valid", reason=reason,
                reproduction="blocked", modules=[], impact="",
                action={"type": "manual_review", "content": reason})


def escape(value):
    # 避免 Shell 中成对的美元符号在 Markdown 中触发数学公式渲染。
    return _escape_comment_text(_ADDRESS.sub("〔邮箱已隐藏〕", value)).replace("$", "&#36;")


def format_comment(result):
    """仅文档验证结果生成评论，处理建议由下游执行。"""
    if "verdict" not in result or "action" not in result:
        return ""
    label = VERDICTS[result["verdict"]]
    lines = [f"### Issue 有效性分析 · {label}（文档）", "", escape(result["reason"])]
    if result["modules"]:
        lines.extend(["", "**相关模块** " + escape("、".join(result["modules"]))])
    if result["impact"]:
        lines.extend(["", "**影响范围** " + escape(result["impact"])])
    if result["action"]["type"] == "request_info":
        lines.extend(["", "**请提交者补充** " + escape(result["action"]["content"])])
    return "\n".join(lines)
