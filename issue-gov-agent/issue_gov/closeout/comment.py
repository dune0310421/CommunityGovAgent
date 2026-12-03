"""超时关闭提醒。文案独立于规范性检查的评论模板。"""

import yaml

from common.errors import IssueProcessingError
from issue_gov.paths import config_dir


def close_notice(days: int) -> str:
    """生成关闭提醒正文，不包含幂等标记。

    Args:
        days: 配置的工作日数量，填入文案。
    Returns:
        可直接发表的提醒文字。
    Raises:
        IssueProcessingError: 模板缺失或无法填入工作日数量。不自动重试。
    """
    path = config_dir() / "closeout" / "comment.yml"
    try:
        templates = yaml.safe_load(path.read_text(encoding="utf-8"))
        text = templates["close_timeout"].format_map({"days": days}).strip()
    except (OSError, yaml.YAMLError, AttributeError, KeyError, ValueError, TypeError):
        raise IssueProcessingError("关闭提醒模板无效", retryable=False) from None
    if not text:
        raise IssueProcessingError("关闭提醒模板无效", retryable=False)
    return text
