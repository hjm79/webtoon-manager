"""Real SQLite and ZIP writes around a fake KakaoPage HTTP service."""

import asyncio
import errno
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import db, kakao_page_download as kp, repository, subscription_scope, waitfree_sync
from app.repository import waitfree_receipts
from app.scheduler import waitfree_job
from fake_kakao_rental_site import R, Site, item


class Provider(Site):
    def __init__(self, episodes, *, response="success", stale_catalog=False):
        super().__init__(episodes, waitfree=True)
        self.response = response
        self.stale_catalog = stale_catalog
        self.ready_requests = []

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=False):
        if self.response == "lost_before_grant":
            self.lose_without_effect.add(data["product_id"])
        response = super().post(url, data, headers, timeout, allow_redirects)
        if self.response == "interrupted":
            raise asyncio.CancelledError()
        if self.response == "503_after_grant":
            return R(status=503)
        response._d["result"]["waitfree_charged_at"] = "2099-01-01T00:00:00+09:00"
        return response

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=False):
        result = super().get(url, params, headers, timeout, allow_redirects)
        if "ready_to_use" in str(url):
            self.ready_requests.append(params["product_id"])
        if self.stale_catalog and "product/list" in str(url):
            for entry in result._d["result"]["list"]:
                entry["item"]["service_property"] = {}
        return result


def new_client(site):
    return kp.KakaoPageClient(site, {}, 3)


async def run(site, series_id, root, **kwargs):
    async def metadata(*args):
        pass

    with patch.object(kp.runner, "write_series_metadata", metadata):
        return await kp.run_download(new_client(site), series_id=series_id, title=None,
                                     download_root=root, max_episodes=20, **kwargs)


def reconnect_sqlite():
    # A new login client and SQLite connection use the same disk persisted state.
    db.get_connection().close()
    db._connection = None
    db.get_connection()


async def lost_response_after_grant(root):
    sid = 67000001
    site = Provider([item(1)], response="503_after_grant")
    saved = []
    result = await run(site, sid, root, on_saved=lambda *value: saved.append(value))
    assert [post[1]["ticket_type"] for post in site.posts] == ["RT05"]
    assert site.ready_requests == [5001, 5001]
    assert result.downloaded == [1] and result.ticket_used == 1 and result.waitfree_pending is None
    assert saved == [("작품", "0001_1화.zip", 1, 5001, "waitfree")]
    assert kp.models.read_zip_identity(Path(root) / "작품" / saved[0][1]) == (sid, 5001)
    assert not waitfree_sync.has_receipt(sid)


async def failed_disk_survives_restart(root):
    sid = 67000002
    repository.upsert_new_kakao_webtoon(sid, "작품", status=repository.STATUS_ACTIVE)
    site = Provider([item(1), item(2)], stale_catalog=True)
    with patch.object(kp.runner.os, "link", side_effect=OSError(errno.ENOSPC, "fixture disk full")):
        first = await run(site, sid, root, use_rental_tickets=True)
    assert first.failed == 1 and first.ticket_used == 1 and first.downloaded == []
    assert list((Path(root) / "작품").iterdir()) == []
    assert waitfree_receipts.for_series(sid) == {5001: "opened"}
    charge_at = repository.get_kakao_webtoon(sid)["waitfree_next_at"]

    reconnect_sqlite()
    site.items.append(item(3, free=True))
    due = datetime.now(timezone.utc) + timedelta(minutes=31)
    asserts = []

    async def recover(settings, failures, *, only, now, recover_waitfree_only):
        asserts.append((only[0]["title_id"], now, recover_waitfree_only))
        result = await run(site, sid, root, use_rental_tickets=True, recover_waitfree_only=recover_waitfree_only)
        assert result.downloaded == [1] and result.ticket_used is None
        assert result.saved_files == [(1, 5001, "0001_1화.zip", "waitfree")]
        return [(only[0], result)]

    assert not waitfree_sync.is_enabled()
    with patch.object(waitfree_job, "_download_kakao_subscriptions", recover), \
         patch.object(waitfree_job.download_roots, "download_root_problem", return_value=None):
        await waitfree_job.run_waitfree_recovery_job(now=due - timedelta(minutes=2))
        assert asserts == []
        await waitfree_job.run_waitfree_recovery_job(now=due)
    assert asserts == [(sid, due, True)]
    assert site.ready_requests == [5001, 5001], site.ready_requests
    assert [post[1]["ticket_type"] for post in site.posts] == ["RT05"]
    assert len([name for name in site.gets if name.endswith("ticket/my")]) == 1
    assert kp.models.read_zip_identity(Path(root) / "작품" / "0001_1화.zip") == (sid, 5001)
    assert not (Path(root) / "작품" / "0003_3화.zip").exists()
    assert not waitfree_sync.has_receipt(sid)
    assert repository.get_kakao_webtoon(sid)["waitfree_next_at"] == charge_at


async def uncertain_and_manual_do_not_replay(root):
    sid = 67000003
    site = Provider([item(1), item(2), item(3, free=True)], response="lost_before_grant")
    first = await run(site, sid, root)
    assert first.waitfree_pending == 1 and first.downloaded == [3] and not first.nothing_left
    assert waitfree_receipts.for_series(sid) == {5001: "checking"}
    reconnect_sqlite()
    selected = await kp.download_selected(new_client(site), series_id=sid, title=None,
                                          numbers=[1, 2], download_root=root, use_rental_tickets=True)
    assert selected.waitfree_pending == [1, 2] and not selected.downloaded
    assert [post[1] for post in site.posts] == [{"product_id": 5001, "ticket_type": "RT05"}]
    assert site.ready_requests == [5001, 5001, 5001, 5002], site.ready_requests


async def interrupted_post_and_scope_change(root):
    sid = 67000004
    site = Provider([item(1)], response="interrupted")
    try:
        await run(site, sid, root)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("simulated process stop did not interrupt the grant")
    assert waitfree_receipts.for_series(sid) == {5001: "checking"}
    reconnect_sqlite()
    subscription_scope.set_choice("kakao", sid, "future", [{"episode_no": 1, "product_id": 5001, "available": True, "owned": False}])
    excluded = await run(site, sid, root, recover_waitfree_only=True)
    assert excluded.downloaded == [] and waitfree_receipts.get(sid, 5001)["retry_at"] is None
    subscription_scope.set_choice("kakao", sid, "all", [])
    restored = await run(site, sid, root, recover_waitfree_only=True)
    assert restored.downloaded == [1] and restored.saved_files[0].source == "waitfree"
    assert len(site.posts) == 1 and not waitfree_sync.has_receipt(sid)


async def invalid_time_does_not_block_due_titles():
    now = datetime.now(timezone.utc)
    for sid in (67000005, 67000006, 67000007):
        repository.upsert_new_kakao_webtoon(sid, str(sid), status=repository.STATUS_ACTIVE)
    repository.set_kakao_waitfree_next_at(67000005, "invalid")
    repository.set_kakao_waitfree_next_at(67000006, "0001-01-01T00:00:00")
    repository.set_kakao_waitfree_next_at(67000007, (now - timedelta(minutes=10)).isoformat())
    assert [row["title_id"] for row in waitfree_sync.due_webtoons(now)] == [67000007]


async def main():
    for case in (lost_response_after_grant, failed_disk_survives_restart, uncertain_and_manual_do_not_replay,
                 interrupted_post_and_scope_change):
        with TemporaryDirectory() as root:
            await case(root)
        print(case.__name__)
    await invalid_time_does_not_block_due_titles()
    print("malformed legacy waitfree times isolated")


asyncio.run(main())
