"""작업 실행/진행상황/이력: 지금 실행, 실행 상태, 실행 이력, 메타 동기화."""


import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app import (
    job_status,
    kakao_page_download,
    quick_scan,
    repository,
    schedule_config,
    tracker,
    viewer_scan,
)
from app import scheduler as scheduler_mod
from app.config import get_settings

from app.api.common import (
    RetentionDaysIn,
    RetentionDaysOut,
)


log = logging.getLogger(__name__)

router = APIRouter()



@router.post("/metadata/sync")
async def sync_metadata():
    """받은 웹툰의 info.xml과 표지를 새로 받는다."""
    if job_status.snapshot()["metadata_sync"]["status"] == "running":
        return {"status": "running"}
    settings = get_settings()
    job_status.start("metadata_sync")

    async def _run():
        all_results: list[tracker.MetadataSyncStats] = []
        errors = 0

        def record(platform: str, stats: tracker.MetadataSyncStats) -> None:
            all_results.append(stats)
            job_status.log_line("metadata_sync", f"{platform} 정보 갱신 {stats.updated}개, 작품 실패 {stats.failed}개, 표지 실패 {stats.cover_failed}개")

        job_status.log_line("metadata_sync", "메타 동기화 시작")
        try:
            record("네이버", await tracker.sync_metadata_for_all(settings))
        except Exception as e:
            errors += 1
            job_status.log_line("metadata_sync", f"네이버 오류: {e}")

        try:
            if await asyncio.to_thread(repository.get_setting, "kakao_webtoons_enabled") == "1":
                job_status.log_line("metadata_sync", "카카오 메타 동기화 시작")
                async with kakao_page_download.new_session() as kakao_session:
                    kakao_client = kakao_page_download.client_or_anonymous(kakao_session, settings.request_timeout_seconds)
                    record("카카오", await tracker.sync_kakao_metadata(kakao_client, settings))
                    kakao_page_download.persist_refreshed_cookies(kakao_client)
        except Exception as e:
            errors += 1
            job_status.log_line("metadata_sync", f"카카오 오류: {e}")

        failures = errors + sum(stats.failed + stats.cover_failed for stats in all_results)
        updated = sum(stats.updated for stats in all_results)
        job_status.finish("metadata_sync", success=failures == 0, outcome="partial" if failures and updated else None)

    asyncio.create_task(_run())
    return {"status": "started"}


@router.post("/jobs/report/run")
async def run_report_job_now():
    """수동 버튼으로 누른 실행은 실제 테스트 목적이므로, 지난 발송 이후 기록이
    없어도 최근 기록으로라도 발송해서 실제로 잘 오는지 확인할 수 있게 한다."""
    asyncio.create_task(scheduler_mod.run_test_report())
    return {"status": "started"}


@router.get("/jobs/status")
async def jobs_status():
    return await asyncio.to_thread(job_status.snapshot)


@router.get("/jobs/history")
async def jobs_history(limit_per_job: int = Query(10, ge=1, le=30)):
    """스케줄대로 자동 실행된 잡이 실제로 돌았는지/성공했는지 나중에 확인할 수 있는 이력."""
    history = await asyncio.to_thread(repository.list_job_history, limit_per_job)
    await viewer_scan.confirm_history_files(history)
    for entry in history:
        for title in entry["download_details"].get("titles", ()):
            for episode in title["episodes"]:
                episode.pop("series_ref")
                episode.pop("filename")
    from app.repository.scheduled_download import list_recent_slots

    slots = await asyncio.to_thread(list_recent_slots, limit_per_job * 2)
    logged_slots = {(slot["platform"], slot["scheduled_at"]) for entry in history
                    if entry["status"] in {"success", "error", "partial", "cancelled"}
                    and (slot := entry["download_details"].get("slot"))}
    for slot in slots:
        if slot["state"] == "success" or (slot["state"] == "error" and not slot["reason"]):
            continue
        if slot["state"] in {"error", "cancelled"} and (slot["platform"], slot["scheduled_at"]) in logged_slots:
            continue
        started_at = datetime.fromtimestamp(slot["scheduled_at"], timezone.utc).isoformat()
        history.append({
            "id": None, "job_name": "download", "started_at": started_at, "finished_at": None,
            "status": slot["state"], "log": [],
            "download_details": {"slot": {key: slot[key] for key in ("platform", "scheduled_at", "retry_at")}},
        })
    return sorted(history, key=lambda entry: entry["started_at"], reverse=True)


@router.delete("/jobs/history/{entry_id}")
async def delete_job_history_entry(entry_id: int):
    await asyncio.to_thread(repository.delete_job_history_entry, entry_id)
    return {"status": "deleted"}


@router.delete("/jobs/history")
async def clear_all_job_history():
    await asyncio.to_thread(repository.clear_job_history)
    return {"status": "cleared"}


_KEY_JOB_HISTORY_RETENTION_DAYS = "job_history_retention_days"


@router.get("/jobs/history/retention-days", response_model=RetentionDaysOut)
async def get_job_history_retention_days():
    value = await asyncio.to_thread(repository.get_setting, _KEY_JOB_HISTORY_RETENTION_DAYS)
    return RetentionDaysOut(retention_days=int(value) if value else 0)


@router.post("/jobs/history/retention-days", response_model=RetentionDaysOut)
async def set_job_history_retention_days(payload: RetentionDaysIn):
    await asyncio.to_thread(
        repository.set_setting, _KEY_JOB_HISTORY_RETENTION_DAYS, str(payload.retention_days) if payload.retention_days > 0 else None
    )
    return await get_job_history_retention_days()


class QuickScanIn(BaseModel):
    scope: list[str] | None = None  # 확인할 그룹(etc=요일을 모르는 작품, mon~sun) — 없으면 전부(기타 먼저, 오늘부터 요일별로)


@router.post("/jobs/quick-scan/run")
async def trigger_quick_scan(payload: QuickScanIn | None = None):
    """빠른 상태 스캔(완결/휴재/요일만 가볍게) — 수동 실행 버튼과 전체목록 새로고침이 부른다(새로고침은 오늘/선택한 요일/기타만 범위로)."""
    scope = None
    if payload is not None and payload.scope is not None:
        invalid = [group for group in payload.scope if group not in ("etc", *quick_scan.WEEK)]
        if invalid:
            raise HTTPException(status_code=400, detail=f"알 수 없는 범위: {invalid}")
        scope = set(payload.scope)
    asyncio.create_task(scheduler_mod.run_quick_scan_job(scope))
    return {"status": "started"}


@router.post("/jobs/discovery/run")
async def trigger_discovery_job():
    asyncio.create_task(scheduler_mod.run_discovery_job())
    return {"status": "started"}


def _default_manual_download_target() -> str:
    """"지금 실행"을 대상 없이 부르면, 등록된(꺼지지 않은) 다운로드 스케줄들이 받는 플랫폼 전체를 받는다. 스케줄이
    없으면 네이버만(예전 동작)."""
    platforms: set[str] = set()
    for entry in schedule_config.get_download_schedules(scheduler_mod.DEFAULT_SCHEDULES["download_job"]):
        if entry.mode != "off":
            platforms |= {"naver", "kakao"} if entry.target == "both" else {entry.target}
    if platforms == {"kakao"}:
        return "kakao"
    return "both" if platforms == {"naver", "kakao"} else "naver"


@router.post("/jobs/download/run")
async def trigger_download_job(target: str | None = None):
    if target is None:
        target = await asyncio.to_thread(_default_manual_download_target)
    if target not in schedule_config.VALID_TARGETS:
        raise HTTPException(status_code=400, detail=f"대상은 {schedule_config.VALID_TARGETS} 중 하나여야 합니다.")
    asyncio.create_task(scheduler_mod.run_download_job(target))
    return {"status": "started", "target": target}
