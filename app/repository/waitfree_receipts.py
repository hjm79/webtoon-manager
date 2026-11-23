"""WaitFree requests awaiting entitlement confirmation or a successfully published ZIP."""

from app.db import fetchall, fetchone, write_transaction
from app.repository.common import STATUS_ACTIVE


def for_series(series_id: int) -> dict[int, str]:
    rows = fetchall("SELECT product_id, state FROM kakao_waitfree_receipts WHERE series_id = ?", (series_id,))
    return {row["product_id"]: row["state"] for row in rows}


def has_receipt(series_id: int) -> bool:
    return fetchone("SELECT 1 FROM kakao_waitfree_receipts WHERE series_id = ? LIMIT 1", (series_id,)) is not None


def get(series_id: int, product_id: int):
    return fetchone("SELECT state, retry_at FROM kakao_waitfree_receipts WHERE series_id = ? AND product_id = ?",
                    (series_id, product_id))


def retry_times() -> dict[int, str]:
    rows = fetchall(
        """SELECT r.series_id, MIN(r.retry_at) AS retry_at FROM kakao_waitfree_receipts AS r
           JOIN kakao_webtoons AS w ON w.title_id = r.series_id
           WHERE w.status = ? AND r.retry_at IS NOT NULL GROUP BY r.series_id""",
        (STATUS_ACTIVE,),
    )
    return {row["series_id"]: row["retry_at"] for row in rows}


def claim(series_id: int, product_id: int, retry_at: str) -> bool:
    """Commit before POST so a restarted process only rechecks the exact product."""
    with write_transaction() as conn:
        cursor = conn.execute(
            """INSERT INTO kakao_waitfree_receipts (series_id, product_id, state, retry_at)
               SELECT ?, ?, 'checking', ?
               WHERE NOT EXISTS (SELECT 1 FROM kakao_waitfree_receipts WHERE series_id = ? AND retry_at IS NOT NULL)
               ON CONFLICT (series_id, product_id) DO NOTHING""", (series_id, product_id, retry_at, series_id)
        )
        return cursor.rowcount == 1


def confirm(series_id: int, product_id: int, retry_at: str) -> None:
    with write_transaction() as conn:
        conn.execute(
            "UPDATE kakao_waitfree_receipts SET state = 'opened', retry_at = ? WHERE series_id = ? AND product_id = ?",
            (retry_at, series_id, product_id),
        )


def set_retry(series_id: int, product_id: int, retry_at: str | None) -> None:
    with write_transaction() as conn:
        conn.execute("UPDATE kakao_waitfree_receipts SET retry_at = ? WHERE series_id = ? AND product_id = ? AND retry_at IS NOT ?",
                     (retry_at, series_id, product_id, retry_at))


def postpone_due(series_id: int, now: str, retry_at: str) -> None:
    with write_transaction() as conn:
        conn.execute(
            "UPDATE kakao_waitfree_receipts SET retry_at = ? WHERE series_id = ? AND retry_at <= ?",
            (retry_at, series_id, now),
        )


def complete(series_id: int, product_id: int) -> None:
    with write_transaction() as conn:
        conn.execute("DELETE FROM kakao_waitfree_receipts WHERE series_id = ? AND product_id = ?", (series_id, product_id))
