"""Download outcomes survive restart; only the exact successful viewer proof can mark a ZIP."""
import asyncio
from unittest.mock import AsyncMock, patch

from app import db, job_status, repository, viewer_scan
from app.api.jobs import jobs_history

slot = 1_795_000_000
with db.write_transaction() as conn:
    conn.execute("INSERT INTO scheduled_download_slots(platform, scheduled_at, state) VALUES (?, ?, ?)",
                 ("kakao", slot, "running"))

job_status.start("download")
job_status.set_download_slot(slot, "kakao")
for number, name, source in ((1, "0001.zip", "public_free"), (2, "0002 [kp-id].zip", "waitfree")):
    job_status.record_download_file("kakao", 123, "작품", number, source, series_ref="폴더", filename=name)
    if number == 1:
        job_status.start("download")
        job_status.set_download_slot(slot, "kakao")
job_status.set_download_result("kakao", 123, "작품", "waitfree_waiting")
job_status.finish("download", True)
assert db.fetchone("SELECT state FROM scheduled_download_slots")[0] == "success"


async def run():
    history = repository.list_job_history()
    title = history[0]["download_details"]["titles"][0]
    assert title["outcome"] == "waitfree_waiting"
    assert [e["indexed"] for e in title["episodes"]] == [False, False]
    match = ("kakao", "폴더", "0002 [kp-id].zip")
    probe = AsyncMock(return_value={match})
    with (
        patch.object(viewer_scan.viewer_connection, "integrated", return_value=True),
        patch.object(viewer_scan.viewer_connection, "internal_base", return_value="http://viewer"),
        patch.object(viewer_scan, "is_ready", return_value=True),
        patch.object(viewer_scan, "get_token", return_value="test-token"),
        patch.object(viewer_scan.webtoon_server_client, "confirm_indexed_chapters", probe),
    ):
        result = await jobs_history(10)
    proof = result[0]["download_details"]["titles"][0]["episodes"]
    assert proof == [
        {"number": 1, "source": "public_free", "indexed": False},
        {"number": 2, "source": "waitfree", "indexed": True},
    ], proof
    assert probe.await_args.args[-1] == [("kakao", "폴더", "0001.zip"), match]
    assert repository.list_job_history()[0]["download_details"]["titles"][0]["episodes"][1]["indexed"]


asyncio.run(run())
