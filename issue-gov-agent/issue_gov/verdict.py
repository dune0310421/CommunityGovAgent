"""检查结论到标签的对应关系。打标签和超时关闭共用，避免两处各写一套。"""

CHECK_PASSED_LABEL = "issue-check-passed"
CHECK_FAILED_LABEL = "issue-check-failed"


def verdict_labels(summary: dict) -> tuple[str, str] | None:
    """按检查结论选择要写入的标签，以及需要去掉的相反标签。

    摘要里的 label_verdict 优先。没有该字段时，通过、以及未匹配但推荐认为不适用，
    使用 issue-check-passed。部分匹配和其余未匹配使用 issue-check-failed。
    模板故障、关闭和未变化没有结论时不改标签。

    Args:
        summary: 分析摘要。可包含 label_verdict、status 和 recommendation_status。
    Returns:
        (要添加的标签, 要移除的相反标签)；没有结论时返回 None。
    """
    verdict = summary.get("label_verdict")
    if verdict == "passed":
        return CHECK_PASSED_LABEL, CHECK_FAILED_LABEL
    if verdict == "failed":
        return CHECK_FAILED_LABEL, CHECK_PASSED_LABEL
    if verdict == "unchanged":
        return None
    status = summary.get("status")
    passed = status == "pass" or (
        status == "no_match" and summary.get("recommendation_status") == "not_applicable")
    if passed:
        return CHECK_PASSED_LABEL, CHECK_FAILED_LABEL
    if status in {"partial_match", "no_match"}:
        return CHECK_FAILED_LABEL, CHECK_PASSED_LABEL
    return None
