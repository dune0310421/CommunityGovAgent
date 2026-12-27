"""按检查任务列表调用对应工具，并把多项结果收成消费者沿用的一份分析结果。"""

from dataclasses import dataclass
from typing import Any

from common.errors import ProcessingError
from issue_gov.checks.base import VALIDITY, CheckTask, is_default_checks, parse_checks
from issue_gov.checks.registry import get_tool, run_tasks
from issue_gov.checks.tools.validity.comment import format_comment
from issue_gov.checks.tools.compliance.run import analyze_issue, should_publish_comment

__all__ = ["analyze_issue", "run_checks", "should_publish_comment"]


@dataclass(frozen=True)
class CheckContext:
    """一次 Issue 读取后，各检查工具都能用的公共输入。不含某个工具的私有参数。"""

    title: str
    body: str
    template_files: list[dict[str, str]]
    agent_api_key: str
    model: str
    base_url: str
    repository: str
    number: int
    maintainers: tuple[str, ...]
    previously_commented: bool
    agent_api_keys: tuple[str, ...] | None
    llm_key_retries: int
    llm_key_retry_interval: float
    prior_snapshot: dict[str, Any] | None = None
    compliance_summary: dict[str, Any] | None = None
    validity_profile: dict | None = None
    created_at: str | None = None
    validity_expires_at: float | None = None
    validity_budget: dict | None = None


def run_checks(
    title: str, body: str, template_files: list[dict[str, str]],
    agent_api_key: str, model: str = "", base_url: str = "", *,
    repository: str, number: int, maintainers: tuple[str, ...] = (),
    previously_commented: bool = False,
    agent_api_keys: tuple[str, ...] | None = None,
    llm_key_retries: int = 2,
    llm_key_retry_interval: float = 10,
    checks: Any = None,
    prior_snapshot: dict[str, Any] | None = None,
    validity_profile: dict | None = None, created_at: str | None = None,
) -> dict[str, Any]:
    """执行消息中的检查列表。配置了验证环境的仓库在规范性通过后继续验证。

    只有一项时原样返回该工具的结果，和原先的单次分析相同。
    有效性分析与规范性检查共用评论，标签和到期关闭沿用规范性结论。
    """
    try:
        tasks = parse_checks(checks)
    except ValueError as exc:
        raise ProcessingError(str(exc), retryable=False) from None
    if validity_profile is not None and is_default_checks(checks):
        tasks = (*tasks, CheckTask(VALIDITY))
    context = CheckContext(
        title, body, template_files, agent_api_key, model, base_url,
        repository, number, maintainers, previously_commented,
        agent_api_keys, llm_key_retries, llm_key_retry_interval,
        prior_snapshot, validity_profile=validity_profile, created_at=created_at,
    )
    return _combine(run_tasks(context, tasks))


def run_validity(issue, saved, profile, config, repository, number):
    """仅运行有效性检查，复用同一版 Issue 的规范性结论和公开评论。"""
    context = CheckContext(
        issue["title"], issue.get("body") or "", [], config.agent_api_key, config.llm_model,
        config.llm_base_url, repository, number, (), False,
        (config.agent_api_keys or (config.agent_api_key,)) if config.llm_failover else None,
        config.llm_key_retries, config.llm_key_retry_interval, compliance_summary=saved["summary"],
        validity_profile=profile, created_at=issue.get("created_at"), validity_expires_at=saved.get("expires_at"),
        validity_budget=saved.get("budget"),
    )
    validity = get_tool(VALIDITY).run(context, {})
    comment = format_comment(validity)
    if comment and saved["comment"]:
        comment = saved["comment"] + "\n\n" + comment
    return {"summary": {"status": validity.get("status", "completed"), "validity": validity},
            "comment": comment, "publish_comment": bool(comment), "maintainer_suggestion": None}


def _combine(results: list[dict[str, Any]]) -> dict[str, Any]:
    """单项结果保持原结构。多项结果把各检查摘要放进 summary.checks。"""
    if len(results) == 1:
        return results[0]
    summaries = [item["summary"] for item in results]
    comments = [item["comment"] for item in results if item.get("comment")]
    suggestion = next((item["maintainer_suggestion"] for item in results if item.get("maintainer_suggestion")), None)
    recommendation = next((item.get("recommendation_status") for item in summaries if item.get("recommendation_status")), None)
    return {
        "summary": {"status": summaries[0].get("status"), "recommendation_status": recommendation, "checks": summaries},
        "comment": "\n\n".join(comments),
        "publish_comment": any(item.get("publish_comment") for item in results),
        "maintainer_suggestion": suggestion,
    }
