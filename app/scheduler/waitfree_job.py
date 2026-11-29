"""기다무 충전 시각 다운로드 — 1분마다 저장된 충전 시각만 보고(서버 요청 없음), 시각이 지난 작품만 한 개씩 받는다.

"기다무 충전 시각에 맞춰 자동 다운로드" 옵션이 켜져 있을 때만 등록된다(schedule.apply_waitfree_job). 받을 작품이 없으면 서버에 요청도, 작업 상태/이력도 만들지 않는다.
정기/수동 다운로드가 돌고 있으면 이번 틱은 건너뛴다(같은 작품을 동시에 받지 않는다 — 1분 뒤 다시 확인). 같은 작품을 연속으로 두드리지 않도록
충전 시각이 그대로면 10분, 오류/로그인 문제면 30분 뒤로 미룬다(waitfree_sync).
"""
import asyncio
import logging
from datetime import datetime, timezone

from app import download_roots, job_status, kakao_page_download, repository, waitfree_sync
from app.config import get_settings
from app.scheduler import download_job
from app.scheduler.download_job import _download_job_lock
from app.scheduler.kakao_download import _download_kakao_subscriptions

log = logging.getLogger(__name__)


async def run_waitfree_due_job(now: datetime | None = None) -> None:
    if not waitfree_sync.is_enabled():
        return
    now = now or datetime.now(timezone.utc)
    await _run_due_job(waitfree_sync.due_webtoons(now), now)


async def run_waitfree_recovery_job(now: datetime | None = None) -> None:
    """Recheck existing grants while valid, independent of optional charge-time downloads."""
    now = now or datetime.now(timezone.utc)
    await _run_due_job(waitfree_sync.due_receipt_webtoons(now), now, recover_waitfree_only=True)


async def _run_due_job(due: list[dict], now: datetime, *, recover_waitfree_only: bool = False) -> None:
    if not due:
        return
    queued = {(row["platform"], row["title_id"]) for row in repository.list_download_queue(include_failed=False)}
    due = [row for row in due if ("kakao", str(row["title_id"])) not in queued]
    if not due:
        return  # 서버에 요청도, 작업 상태/이력도 만들지 않는다
    if download_job.download_busy() or kakao_page_download.download_lock.locked():
        return  # 정기/수동 다운로드가 돌고 있다 — 같은 작품을 동시에 받지 않도록 1분 뒤에 다시 확인한다
    async with _download_job_lock:
        titles = {("kakao", str(row["title_id"])) for row in due}
        download_job._active_batch_titles.update(titles)
        try:
            await _run_waitfree_batch(due, now, recover_waitfree_only=recover_waitfree_only)
        finally:
            download_job._active_batch_titles.difference_update(titles)


async def _run_waitfree_batch(due: list[dict], now: datetime, *, recover_waitfree_only: bool = False) -> None:
    settings = get_settings()
    problem = await asyncio.to_thread(download_roots.download_root_problem, "kakao", settings)
    if problem:
        log.warning("기다무 다운로드 보류 · %s", problem)
        if recover_waitfree_only:
            for row in due:
                waitfree_sync.postpone_receipt_retry(row["title_id"], now)
        return
    job_status.start("download")
    action = "기다무 사용 확인 또는 다시 받기" if recover_waitfree_only else "기다무 충전 시각 다운로드"
    job_status.log_line("download", f"{action} · 작품 {len(due)}개: " + ", ".join(w["title"] for w in due))
    had_error = False
    outcomes: list = []
    failures: list[dict] = []
    try:
        options = {"recover_waitfree_only": True} if recover_waitfree_only else {}
        outcomes = await _download_kakao_subscriptions(settings, failures, only=due, now=now, **options)
    except Exception as e:
        had_error = True
        log.error("기다무 충전 시각 다운로드 중 예외: %s", e)
        job_status.log_line("download", f"기다무 충전 시각 다운로드 중 오류: {e}")
    had_error = had_error or bool(failures)
    had_pending = False
    failure_titles = {failure["title_name"] for failure in failures if failure.get("title_name")}
    done = {webtoon["title_id"]: result for webtoon, result in outcomes}
    for webtoon in due:
        result = done.get(webtoon["title_id"])
        failed = (
            result is None or getattr(result, "error", None) is not None or getattr(result, "failed", None) is not None
            or webtoon["title"] in failure_titles or getattr(result, "title", None) in failure_titles
        )
        current = repository.get_kakao_webtoon(webtoon["title_id"]) or webtoon
        next_at = current.get("waitfree_next_at")
        pending = getattr(result, "waitfree_pending", None) is not None
        had_pending = had_pending or pending
        if recover_waitfree_only:
            waitfree_sync.postpone_receipt_retry(webtoon["title_id"], now)
            had_error = had_error or failed
            continue
        if failed:
            waitfree_sync.delay(webtoon["title_id"], waitfree_sync.ERROR_MINUTES, now)
            had_error = True
        elif pending and not waitfree_sync.has_receipt(webtoon["title_id"]):
            waitfree_sync.delay(webtoon["title_id"], waitfree_sync.ERROR_MINUTES, now)
        elif next_at and not waitfree_sync.is_waiting(current, now):
            if getattr(result, "ticket_used", None) is not None:
                waitfree_sync.delay(webtoon["title_id"], waitfree_sync.RETRY_MINUTES, now)  # 기다무로 열었는데 충전 시각이 그대로 — 서버 반영이 늦은 것이니 잠시 뒤에 다시
            else:
                # 아무것도 못 열었는데 새 충전 시각도 없다(사용 거절 등) — 10분마다 두드리지 않고 지운다. 다음 정기 다운로드가 다시 확인해 시각을 채운다.
                waitfree_sync.forget(webtoon["title_id"])
                job_status.log_line("download", f"[{webtoon['title']}] 기다무를 쓰지 못했고 다음 충전 시각도 알 수 없어, 다음 정기 다운로드 때 다시 확인합니다")
    if had_pending and not had_error:
        job_status.finish("download", success=False, outcome="partial")
    else:
        job_status.finish("download", success=not had_error)
