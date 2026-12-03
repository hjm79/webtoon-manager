"""구독 작품 목록이 작품마다 마지막으로 받은 회차, 가장 최근 실행 결과, 안 받은 무료 회차 기준, 기다무 충전 시각을 함께 준다."""
import asyncio
import json
from datetime import datetime

import httpx

from app import db, repository
import app.main as main

db.get_connection()
repository.upsert_new("11", "네이버 작품")
repository.set_status("11", repository.STATUS_ACTIVE)
repository.update_last_downloaded_no("11", 8)
repository.update_latest_episode_no("11", 10)
repository.upsert_new_kakao_webtoon(22, "카카오 작품")
repository.set_kakao_waitfree_next_at(22, "2030-01-02T03:04:05+00:00")
repository.set_kakao_waitfree_remaining(22, 3, 1, 180)

repository.add_episode_history("11", "네이버 작품", 7, "7화", "success")
repository.add_episode_history("11", "네이버 작품", 8, "8화", "success")
repository.add_episode_history("11", "네이버 작품", 9, "9화", "failed", "network")
repository.add_episode_history("22", "카카오 작품", 3, "3화", "success", platform="kakao")


def details(*titles):
    return json.dumps({"titles": [{"platform": p, "title_id": t, "title": "", "outcome": o, "episodes": [{}] * n} for p, t, o, n in titles]})


with db.write_transaction() as conn:
    for started, titles in (("2026-11-27T18:00:00+00:00", details(("kakao", "22", "saved", 1), ("naver", "11", "saved", 2))),
                            ("2026-11-28T18:00:00+00:00", details(("kakao", "22", "waitfree_waiting", 0)))):
        conn.execute("INSERT INTO job_history (job_name, started_at, finished_at, status, log, download_details) VALUES ('download', ?, ?, 'success', '[]', ?)",
                     (started, started, titles))
    conn.execute("INSERT INTO job_history (job_name, started_at, finished_at, status, log, download_details) VALUES ('discovery', '2026-11-29T00:00:00+00:00', '', 'success', '[]', '{}')")

episodes = repository.last_downloaded_episodes()
assert episodes[("naver", "11")]["episode_no"] == 8 and episodes[("naver", "11")]["subtitle"] == "8화"  # 실패한 9화는 받은 것으로 치지 않는다
results = repository.latest_download_results()
assert results[("kakao", "22")] == {"outcome": "waitfree_waiting", "received": 0, "at": "2026-11-28T18:00:00+00:00"}  # 가장 최근 실행이 이긴다
assert results[("naver", "11")] == {"outcome": "saved", "received": 2, "at": "2026-11-27T18:00:00+00:00"}


async def status_rows():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.get("/api/workflow/status")
    assert response.status_code == 200, response.text
    rows = {row["title_id"]: row for row in response.json()["subscriptions"]}
    naver, kakao = rows["11"], rows["22"]
    assert naver["last_downloaded_no"] == 8 and naver["latest_episode_no"] == 10 and naver["waitfree_next_at"] is None
    assert naver["last_episode"]["episode_no"] == 8 and naver["last_result"]["received"] == 2
    assert kakao["latest_episode_no"] is None and kakao["waitfree_next_at"] == "2030-01-02T03:04:05+00:00"
    assert kakao["last_episode"]["subtitle"] == "3화" and kakao["last_result"]["outcome"] == "waitfree_waiting"
    assert kakao["waitfree_left"] == 3 and kakao["rental_left"] == 1 and kakao["waitfree_counted_at"], kakao
    assert datetime.fromisoformat(kakao["waitfree_last_at"]) > datetime.fromisoformat("2030-01-02T09:04:05+00:00"), "남은 3회 × 3시간 → 충전 시각 + 6시간 뒤쯤"
    assert "waitfree_left" not in naver, "네이버 작품에는 기다무 남은 회차가 없다"


asyncio.run(status_rows())
print("subscription overview passed")
