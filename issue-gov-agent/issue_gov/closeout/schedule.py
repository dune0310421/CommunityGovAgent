"""到期记录的写入和领取。检查事务负责武装或取消，关闭进程只领取自己的行。"""

import time

from common.pgstore import DatabaseError
from common.store import connect
from issue_gov.closeout.calendar import CalendarUnavailable, add_working_days
from issue_gov.verdict import CHECK_PASSED_LABEL, verdict_labels

LEASE_SECONDS = 120
MAX_ATTEMPTS = 5


def sync_after_check(db, repository: str, number: int, digest: str, summary: dict,
                     now: float, days: int) -> None:
    """在检查结果同一事务内更新到期记录。没有结论时不改已有记录。

    同一正文再次未通过时保留原来的到期时间。正文变化后仍未通过则重新计时。
    通过则取消等待中的记录。节假日数据不足时记为 failed，不估算日期。
    """
    labels = verdict_labels(summary)
    if labels is None:
        return
    if labels[0] == CHECK_PASSED_LABEL:
        cancel_open(db, repository, number, now, None)
        return
    row = db.execute("""SELECT content_hash, state FROM issue_deadlines
                        WHERE repository = ? AND issue_number = ?""",
                     (repository, number)).fetchone()
    if row is not None and row["content_hash"] == digest and row["state"] in ("armed", "closing", "closed"):
        return
    due, state, error = _due_state(now, days)
    db.execute("""INSERT INTO issue_deadlines
                  (repository, issue_number, content_hash, failed_at, due_at, state, owner,
                   lease_until, attempts, comment_marker, last_error, updated_at)
                  VALUES (?, ?, ?, ?, ?, ?, NULL, 0, 0, NULL, ?, ?)
                  ON CONFLICT(repository, issue_number) DO UPDATE SET
                    content_hash=excluded.content_hash, failed_at=excluded.failed_at,
                    due_at=excluded.due_at, state=excluded.state, owner=NULL, lease_until=0,
                    attempts=0, comment_marker=NULL, last_error=excluded.last_error,
                    updated_at=excluded.updated_at""",
               (repository, number, digest, now, due, state, error, now))


def cancel_open(db, repository: str, number: int, now: float, reason: str | None) -> None:
    """取消尚未关闭成功的到期记录。已关闭的记录保持不变。"""
    db.execute("""UPDATE issue_deadlines SET state='cancelled', owner=NULL, lease_until=0,
                  last_error=?, updated_at=?
                  WHERE repository=? AND issue_number=? AND state IN ('armed', 'closing', 'failed')""",
               (reason, now, repository, number))


def claim(config, now: float, owner: str) -> dict | None:
    """领取一条到期记录。租约过期的 closing 可以再次领取。没有到期记录时返回 None。"""
    if config.database_url:
        return _claim_postgres(config.database_url, now, owner)
    return _claim_sqlite(config, now, owner)


def release(db, repository: str, number: int, owner: str, digest: str, *,
            due_at: float, now: float, reason: str) -> int:
    """把仍由当前持有者处理的记录放回 armed，不增加失败次数。"""
    updated = db.execute("""UPDATE issue_deadlines SET state='armed', owner=NULL, lease_until=0,
                            due_at=?, last_error=?, updated_at=?
                            WHERE repository=? AND issue_number=? AND owner=?
                              AND content_hash=? AND state='closing'""",
                         (due_at, reason, now, repository, number, owner, digest))
    return updated.rowcount


def finish(db, repository: str, number: int, owner: str, digest: str, state: str,
           now: float, reason: str | None) -> int:
    """结束当前持有者的这次领取。持有者或正文已变时匹配 0 行。"""
    updated = db.execute("""UPDATE issue_deadlines SET state=?, owner=NULL, lease_until=0,
                            last_error=?, updated_at=?
                            WHERE repository=? AND issue_number=? AND owner=?
                              AND content_hash=? AND state='closing'""",
                         (state, reason, now, repository, number, owner, digest))
    return updated.rowcount


def note_failure(db, repository: str, number: int, owner: str, digest: str, *,
                 now: float, due_at: float, reason: str, terminal: bool) -> int:
    """记录一次平台失败。不可重试或达到次数后变为 failed。"""
    updated = db.execute("""UPDATE issue_deadlines SET attempts=attempts + 1,
                            state=CASE WHEN ? = 1 OR attempts + 1 >= ? THEN 'failed' ELSE 'armed' END,
                            owner=NULL, lease_until=0, due_at=?, last_error=?, updated_at=?
                            WHERE repository=? AND issue_number=? AND owner=?
                              AND content_hash=? AND state='closing'""",
                         (1 if terminal else 0, MAX_ATTEMPTS, due_at, reason, now,
                          repository, number, owner, digest))
    return updated.rowcount


def note_cooldown(db, until: float) -> None:
    """写入平台冷却时间。已有更晚的冷却时保持原值。"""
    db.execute("""INSERT INTO api_cooldown(name, until) VALUES ('atomgit', ?)
                  ON CONFLICT(name) DO UPDATE SET until =
                      CASE WHEN excluded.until > api_cooldown.until
                           THEN excluded.until ELSE api_cooldown.until END""",
               (until,))


def ensure_marker(db, repository: str, number: int, owner: str, digest: str,
                  marker: str, now: float) -> str | None:
    """保存关闭说明标记。记录已被他人改写时返回 None。已有标记时沿用原来的。"""
    row = db.execute("""SELECT comment_marker FROM issue_deadlines
                        WHERE repository=? AND issue_number=? AND owner=?
                          AND content_hash=? AND state='closing'""",
                     (repository, number, owner, digest)).fetchone()
    if row is None:
        return None
    if row["comment_marker"]:
        return row["comment_marker"]
    db.execute("""UPDATE issue_deadlines SET comment_marker=?, updated_at=?
                  WHERE repository=? AND issue_number=? AND owner=?
                    AND content_hash=? AND state='closing' AND comment_marker IS NULL""",
               (marker, now, repository, number, owner, digest))
    saved = db.execute("""SELECT comment_marker FROM issue_deadlines
                          WHERE repository=? AND issue_number=? AND owner=?
                            AND content_hash=? AND state='closing'""",
                       (repository, number, owner, digest)).fetchone()
    if saved is None:
        return None
    return saved["comment_marker"]


def held(db, repository: str, number: int, owner: str, digest: str) -> bool:
    """当前领取是否仍对应这次未通过的正文。"""
    row = db.execute("""SELECT 1 FROM issue_deadlines
                        WHERE repository=? AND issue_number=? AND owner=?
                          AND content_hash=? AND state='closing'""",
                     (repository, number, owner, digest)).fetchone()
    return row is not None


def retry_failed(config) -> int:
    """把失败的到期记录按原来的落库时间重新计算后放回 armed。日历仍不可用的留在 failed。"""
    from common.store import initialize

    initialize(config)
    now = time.time()
    with connect(config) as db:
        rows = db.execute("""SELECT repository, issue_number, failed_at FROM issue_deadlines
                             WHERE state='failed'""").fetchall()
    count = 0
    for row in rows:
        try:
            due = add_working_days(float(row["failed_at"]), config.close_after_working_days)
        except CalendarUnavailable:
            continue
        with connect(config) as db:
            updated = db.execute("""UPDATE issue_deadlines SET state='armed', due_at=?, attempts=0,
                                    owner=NULL, lease_until=0, last_error=NULL, updated_at=?
                                    WHERE repository=? AND issue_number=? AND state='failed'""",
                                 (due, now, row["repository"], row["issue_number"]))
            count += updated.rowcount
    return count


def _due_state(now: float, days: int) -> tuple[float | None, str, str | None]:
    try:
        return add_working_days(now, days), "armed", None
    except CalendarUnavailable as exc:
        return None, "failed", str(exc)


def _claim_sqlite(config, now: float, owner: str) -> dict | None:
    lease = now + LEASE_SECONDS
    with connect(config) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT repository, issue_number FROM issue_deadlines
                            WHERE (state='armed' AND due_at IS NOT NULL AND due_at <= ?)
                               OR (state='closing' AND lease_until <= ?)
                            ORDER BY due_at LIMIT 1""", (now, now)).fetchone()
        if row is None:
            return None
        updated = db.execute("""UPDATE issue_deadlines SET state='closing', owner=?, lease_until=?, updated_at=?
                                WHERE repository=? AND issue_number=?
                                  AND ((state='armed' AND due_at IS NOT NULL AND due_at <= ?)
                                       OR (state='closing' AND lease_until <= ?))""",
                             (owner, lease, now, row["repository"], row["issue_number"], now, now))
        if updated.rowcount == 0:
            return None
        claimed = db.execute("""SELECT * FROM issue_deadlines
                                WHERE repository=? AND issue_number=?""",
                             (row["repository"], row["issue_number"])).fetchone()
        return dict(claimed)


def _claim_postgres(database_url: str, now: float, owner: str) -> dict | None:
    import psycopg
    from psycopg.rows import dict_row

    lease = now + LEASE_SECONDS
    statement = """WITH due AS (
                       SELECT repository, issue_number FROM issue_deadlines
                       WHERE (state = 'armed' AND due_at IS NOT NULL AND due_at <= %s)
                          OR (state = 'closing' AND lease_until <= %s)
                       ORDER BY due_at
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1
                   )
                   UPDATE issue_deadlines AS d
                   SET state='closing', owner=%s, lease_until=%s, updated_at=%s
                   FROM due
                   WHERE d.repository = due.repository AND d.issue_number = due.issue_number
                   RETURNING d.repository, d.issue_number, d.content_hash, d.failed_at, d.due_at,
                             d.state, d.owner, d.lease_until, d.attempts, d.comment_marker,
                             d.last_error, d.updated_at"""
    try:
        with psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5) as raw:
            with raw.transaction():
                row = raw.execute(statement, (now, now, owner, lease, now)).fetchone()
    except psycopg.Error:
        raise DatabaseError("数据库不可用") from None
    return dict(row) if row else None
