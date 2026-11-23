"""SQLite ledger for fixed-time downloads and their restart recovery."""

from app.db import read_lock, write_transaction

_PENDING = "('queued','running','blocked_auth','blocked_storage')"
_MAX_ATTEMPTS = 3
_WINDOW_SECONDS = 24 * 60 * 60
_HISTORY_SECONDS = 30 * _WINDOW_SECONDS


def sync_rules(keys: set[str], active_since: int) -> None:
    with write_transaction() as conn:
        current = {row["rule_key"] for row in conn.execute("SELECT rule_key FROM download_schedule_rules")}
        conn.executemany("DELETE FROM download_schedule_rules WHERE rule_key = ?", ((key,) for key in current - keys))
        conn.executemany(
            "INSERT INTO download_schedule_rules (rule_key, active_since) VALUES (?, ?)",
            ((key, active_since) for key in keys - current),
        )


def active_rules() -> dict[str, int]:
    with read_lock() as conn:
        return {row["rule_key"]: row["active_since"] for row in conn.execute("SELECT * FROM download_schedule_rules")}


def recover_interrupted() -> None:
    with write_transaction() as conn:
        conn.execute(
            """
            UPDATE scheduled_download_slots SET
              state = CASE WHEN attempts < ? THEN 'queued' ELSE 'error' END,
              retry_at = NULL, reason = ?
            WHERE state = 'running'
            """,
            (_MAX_ATTEMPTS, "서버가 중단되어 정기 다운로드를 완료하지 못했습니다."),
        )


def prepare_slots(latest: dict[str, int], now: int) -> list[dict]:
    """Remember the latest due slot per platform and preserve its current retry state."""
    with write_transaction() as conn:
        conn.execute("DELETE FROM scheduled_download_slots WHERE scheduled_at < ?", (now - _HISTORY_SECONDS,))
        waiting = conn.execute(
            "SELECT platform, scheduled_at FROM scheduled_download_slots "
            "WHERE state IN ('queued','blocked_auth','blocked_storage')"
        ).fetchall()
        for platform, scheduled_at in waiting:
            if scheduled_at < now - _WINDOW_SECONDS:
                state, reason = "expired", "예약 시각부터 24시간이 지나 복구 기간이 끝났습니다."
            elif latest.get(platform) != scheduled_at:
                state, reason = "cancelled", "예약이 변경되었거나 같은 플랫폼의 새 예약이 도착했습니다."
            else:
                continue
            conn.execute(
                "UPDATE scheduled_download_slots SET state = ?, retry_at = NULL, reason = ? "
                "WHERE platform = ? AND scheduled_at = ?",
                (state, reason, platform, scheduled_at),
            )
        conn.executemany(
            "INSERT OR IGNORE INTO scheduled_download_slots (platform, scheduled_at, state) VALUES (?, ?, 'queued')",
            latest.items(),
        )
        rows = conn.execute(
            """
            SELECT * FROM scheduled_download_slots
            WHERE state IN ('queued','blocked_auth','blocked_storage')
              AND (retry_at IS NULL OR retry_at <= ?)
            ORDER BY scheduled_at, platform DESC
            """,
            (now,),
        ).fetchall()
    return [dict(row) for row in rows]


def claim_slot(platform: str, scheduled_at: int, rule_key: str, now: int) -> bool:
    with write_transaction() as conn:
        return conn.execute(
            """
            UPDATE scheduled_download_slots SET state = 'running', attempts = attempts + 1, retry_at = NULL, reason = ''
            WHERE platform = ? AND scheduled_at = ? AND attempts < ?
              AND scheduled_at >= ? AND (retry_at IS NULL OR retry_at <= ?)
              AND state IN ('queued','blocked_auth','blocked_storage')
              AND EXISTS (
                SELECT 1 FROM download_schedule_rules WHERE rule_key = ? AND active_since <= ?
              )
            """,
            (platform, scheduled_at, _MAX_ATTEMPTS, now - _WINDOW_SECONDS, now, rule_key, scheduled_at),
        ).rowcount == 1


def finish_slot(platform: str, scheduled_at: int, state: str, *, reason: str = "", retry_at: int | None = None) -> None:
    if state == "blocked_storage":
        # A rejected mount preflight never starts a download attempt.
        attempts_delta = 1
    else:
        attempts_delta = 0
    with write_transaction() as conn:
        conn.execute(
            """
            UPDATE scheduled_download_slots SET
              state = CASE WHEN ? = 'blocked_auth' AND attempts >= ? THEN 'error' ELSE ? END,
              retry_at = CASE WHEN ? = 'blocked_auth' AND attempts >= ? THEN NULL ELSE ? END,
              attempts = attempts - ?, reason = ?
            WHERE platform = ? AND scheduled_at = ? AND state = 'running'
            """,
            (state, _MAX_ATTEMPTS, state, state, _MAX_ATTEMPTS, retry_at, attempts_delta, reason, platform, scheduled_at),
        )


def list_recent_slots(limit: int = 20, *, pending_only: bool = False) -> list[dict]:
    where = f"WHERE state IN {_PENDING}" if pending_only else ""
    with read_lock() as conn:
        rows = conn.execute(
            f"SELECT * FROM scheduled_download_slots {where} ORDER BY scheduled_at DESC, platform LIMIT ?",
            (min(100, max(1, limit)),),
        ).fetchall()
    return [dict(row) for row in rows]
