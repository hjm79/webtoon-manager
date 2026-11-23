"""Fixed-time reservations survive overlap and restart without replaying completed work."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import db, job_status, kakao_page_auth, repository, schedule_config
from app.repository import scheduled_download as slots
from app.schedule_config import JobSchedule
from app.scheduler import download_job as runner
from app.scheduler import schedule
from app.scheduler.scheduled_downloads import apply_rules, run_scheduled_downloads
from app.scheduler.waitfree_job import run_waitfree_recovery_job

KST = ZoneInfo("Asia/Seoul")
# Monday and Tuesday give the calendar and the KST day boundary different UTC dates.
MONDAY = datetime(2026, 11, 23, 3, 0, tzinfo=KST)
TUESDAY = MONDAY + timedelta(days=1)


def cron(target="both", *, times=None):
    return JobSchedule(
        mode="cron", target=target,
        cron_times=times or [{"hour": 3, "minute": 0, "days": []}],
    )


def state_by_platform():
    return {row["platform"]: row for row in slots.list_recent_slots() if row["state"] != "cancelled"}


def clear_slots():
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM scheduled_download_slots")
        conn.execute("DELETE FROM download_schedule_rules")


async def upgrade_and_overlap():
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def download(platforms, scheduled=False, partial=False, *, scheduled_at=None):
        seen.append((platforms, scheduled, scheduled_at))
        if not scheduled:
            started.set()
            await release.wait()

    with patch.object(runner, "_run_download_job_impl", download):
        # Prior release did not have identifiable slots. The upgrade starts tracking forward.
        repository.add_job_history("download", MONDAY.isoformat(), MONDAY.isoformat(), "success", [])
        apply_rules([cron()], MONDAY + timedelta(minutes=5))
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=6))
        assert seen == [] and slots.list_recent_slots() == []

        manual = asyncio.create_task(runner.run_download_job("naver"))
        await started.wait()
        await run_scheduled_downloads(now=TUESDAY)
        assert {platform: row["state"] for platform, row in state_by_platform().items()} == {
            "naver": "queued", "kakao": "queued",
        }
        assert seen == [({"naver"}, False, None)]
        release.set()
        await manual
        await asyncio.gather(run_scheduled_downloads("naver", now=TUESDAY), run_scheduled_downloads(now=TUESDAY))
        await run_scheduled_downloads(now=TUESDAY + timedelta(minutes=1))
        assert seen == [
            ({"naver"}, False, None), ({"naver"}, True, int(TUESDAY.timestamp())),
            ({"kakao"}, True, int(TUESDAY.timestamp())),
        ], seen
        assert all(row["state"] == "success" and row["attempts"] == 1 for row in state_by_platform().values())
    print("Upgrade avoids replay and both platform reservations survive a manual collision")


async def restart_and_latest_slot():
    clear_slots()
    now = datetime.now(KST).replace(second=0, microsecond=0)
    first, latest = now - timedelta(minutes=40), now - timedelta(minutes=15)
    times = [{"hour": t.hour, "minute": t.minute, "days": []} for t in (first, latest)]
    entries = [cron("naver", times=times)]
    apply_rules(entries, now - timedelta(days=1))
    schedule_config.set_download_schedules(entries)
    key = f"naver:{latest.weekday()}:{latest.hour * 60 + latest.minute}"
    due = int(latest.timestamp())
    slots.prepare_slots({"naver": due}, int(now.timestamp()))
    assert slots.claim_slot("naver", due, key, int(now.timestamp()))
    assert slots.list_recent_slots()[0]["state"] == "running"

    db._connection.close()
    db._connection = None
    slots.recover_interrupted()
    seen = []
    finished = asyncio.Event()

    async def download(platforms, *, scheduled, scheduled_at):
        seen.append((platforms, scheduled, scheduled_at))
        finished.set()

    with patch.object(runner, "_run_download_job_impl", download):
        scheduler = schedule.create_scheduler()
        heartbeat = scheduler.get_job("scheduled_download_recovery")
        assert heartbeat and heartbeat.max_instances == 1
        assert scheduler.get_job("waitfree_job") is None
        assert scheduler.get_job("waitfree_recovery").func is run_waitfree_recovery_job
        for job in scheduler.get_jobs():
            if job.id != heartbeat.id:
                scheduler.remove_job(job.id)
        scheduler.start()
        try:
            await asyncio.wait_for(finished.wait(), timeout=2)
            assert seen == [({"naver"}, True, due)], seen
            assert len(slots.list_recent_slots()) == 1 and slots.list_recent_slots()[0]["attempts"] == 2
            await run_scheduled_downloads(now=now)
            assert len(seen) == 1
        finally:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
    print("Restart heartbeat recovers the latest interrupted slot from the reopened SQLite database")


async def completed_slot_survives_exit_after_history():
    clear_slots()
    apply_rules([cron("naver")], MONDAY - timedelta(days=1))
    attempts = 0

    async def finish_then_stop(platforms, *, scheduled, scheduled_at):
        nonlocal attempts
        attempts += 1
        job_status.start("download")
        job_status.set_download_slot(scheduled_at, "naver")
        job_status.finish("download", success=True)
        raise asyncio.CancelledError()

    with patch.object(runner, "_run_download_job_impl", finish_then_stop):
        with suppress(asyncio.CancelledError):
            await run_scheduled_downloads(now=MONDAY)
        assert slots.list_recent_slots()[0]["state"] == "success"
        slots.recover_interrupted()
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=1))
        assert attempts == 1
    print("The saved history and completed slot share one transaction and remain complete after restart")


async def days_window_and_disable():
    clear_slots()
    monday_only = cron("naver", times=[{"hour": 3, "minute": 0, "days": ["mon"]}])
    seen = []

    async def download(platforms, *, scheduled, scheduled_at):
        seen.append(scheduled_at)

    with patch.object(runner, "_run_download_job_impl", download):
        apply_rules([monday_only], MONDAY - timedelta(days=2))
        await run_scheduled_downloads(now=TUESDAY + timedelta(seconds=1))
        assert seen == [] and slots.list_recent_slots() == []
        job_status.start("manual")
        try:
            await run_scheduled_downloads(now=MONDAY + timedelta(minutes=20))
        finally:
            job_status.finish("manual", success=True)
        assert slots.list_recent_slots(pending_only=True)[0]["state"] == "queued"
        apply_rules([], MONDAY + timedelta(minutes=22))
        apply_rules([monday_only], MONDAY + timedelta(minutes=23))
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=25))
        assert seen == [] and slots.list_recent_slots()[0]["state"] == "cancelled"
    print("KST weekday rules, recovery horizon, disable, and prospective re-enable are enforced")


async def storage_and_auth():
    clear_slots()
    apply_rules([cron()], MONDAY - timedelta(days=1))
    states = {"naver": "storage", "kakao": "auth"}
    health = {"state": "reauth_required"}
    seen = []

    async def download(platforms, *, scheduled, scheduled_at):
        platform = next(iter(platforms))
        seen.append(platform)
        if states[platform] == "storage":
            raise runner.DownloadStorageBlocked("시험용 디스크 보류")
        if states[platform] == "auth":
            raise kakao_page_auth.KakaoAuthPending("reauth_required")
        if states[platform] == "unknown":
            raise kakao_page_auth.KakaoAuthPending("unknown")

    with patch.object(runner, "_run_download_job_impl", download), patch.object(kakao_page_auth, "status", return_value=health):
        await run_scheduled_downloads(now=MONDAY)
        rows = state_by_platform()
        assert seen == ["naver", "kakao"], seen
        assert rows["naver"]["state"] == "blocked_storage" and rows["naver"]["attempts"] == 0
        assert rows["kakao"]["state"] == "blocked_auth" and rows["kakao"]["retry_at"] is None
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=4))
        assert len(seen) == 2

        states["naver"] = "ready"
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=5))
        assert seen == ["naver", "kakao", "naver"]
        assert state_by_platform()["naver"]["state"] == "success"

        health["state"], states["kakao"] = "healthy", "unknown"
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=6))
        rows = state_by_platform()
        assert rows["kakao"]["retry_at"] == int((MONDAY + timedelta(minutes=11)).timestamp())
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=10))
        assert seen.count("kakao") == 2
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=11))
        assert state_by_platform()["kakao"]["state"] == "error"
        await run_scheduled_downloads(now=MONDAY + timedelta(minutes=20))
        assert seen.count("kakao") == 3
    print("Storage probe waits without spending an attempt; authentication resumes and retries are bounded")


async def pending_confirmation_preserves_title_queue():
    tick = int(MONDAY.timestamp())
    title_id, title = 91234567, "기다무 확인이 필요한 작품"
    repository.upsert_new_kakao_webtoon(title_id, title)
    [queued] = repository.enqueue_download("kakao", str(title_id), title)
    parked = asyncio.Event()
    update = repository.update_download_queue
    pending = True

    async def download(settings, failures, *, only, skip_waiting):
        assert len(only) == 1 and only[0]["title_id"] == title_id
        return [(only[0], SimpleNamespace(waitfree_pending=7 if pending else None))]

    async def finalize(*_args):
        pass

    def observe_update(*args, **kwargs):
        update(*args, **kwargs)
        if kwargs.get("state") == "retry_download":
            parked.set()

    with patch.object(runner, "_download_kakao_subscriptions", download), \
         patch.object(runner.cookie_health, "finalize_and_notify", finalize), \
         patch.object(repository, "update_download_queue", observe_update):
        with patch.object(runner.time, "time", return_value=tick):
            task = asyncio.create_task(runner._run_queued_downloads())
            try:
                await asyncio.wait_for(parked.wait(), 2)
                [row] = repository.list_download_queue()
                assert row["id"] == queued["id"] and row["attempts"] == 1
                assert row["retry_at"] == tick + runner.waitfree_sync.ERROR_MINUTES * 60
                assert job_status.snapshot()["download"]["status"] == "retry_wait"
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        pending = False
        with patch.object(runner.time, "time", return_value=row["retry_at"]):
            await asyncio.wait_for(runner._run_queued_downloads(), 2)
        assert repository.list_download_queue() == []
    print("An ambiguous WaitFree result keeps the original title queue entry and resumes on its backoff")


async def main():
    await upgrade_and_overlap()
    await restart_and_latest_slot()
    await completed_slot_survives_exit_after_history()
    await days_window_and_disable()
    await storage_and_auth()
    await pending_confirmation_preserves_title_queue()


asyncio.run(main())
