"""설정 API — 네이버 로그인 쿠키(NID_AUT/NID_SES, 18세 작품용)를 설정 화면에서 저장/삭제(GET/POST/DELETE /api/settings/naver-login).
저장한 값은 암호화되어 쿠키 파일보다 먼저 쓰이고, 18세 구독 작품이 있으면 저장 전에 실제로 열리는지 확인한다. 실패하면 기존 값을 유지한다."""
import asyncio
import json
import os

import httpx

from app import cookie_health, cookie_loader, db, naver_api, repository
from app.scheduler import download_job
from app.config import get_settings
from app.repository import backup
db.get_connection()
import app.main as m

AUT, SES = "a" * 64, "s" * 300
calls = []
result = {"value": True}


async def fake_check(session, title_id, cookies, timeout):
    calls.append((title_id, cookies))
    return result["value"]

naver_api.check_adult_access = fake_check
started = []
download_job.start_queued_downloads = lambda **kw: started.append(1)


async def main():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app), base_url="http://test") as c:
        url = "/api/settings/naver-login"
        assert (await c.get(url)).json() == {"saved": False, "source": None, "expired": False}
        # 잘못된 값(짧음, 이름까지 붙인 값)은 400, 저장 안 함
        for aut in ("짧음", "NID_AUT=" + AUT):
            r = await c.post(url, json={"nid_aut": aut, "nid_ses": SES}); assert r.status_code == 400, r.text
        assert cookie_loader.get_adult_cookies(get_settings().cookie_file_path) is None
        # 18세 구독 작품이 없으면 확인 없이 저장
        r = await c.post(url, json={"nid_aut": AUT, "nid_ses": SES})
        assert r.status_code == 200 and r.json() == {"saved": True, "source": "settings", "expired": False, "checked": False, "retrying": 0}, r.text
        assert not calls and cookie_loader.get_adult_cookies(get_settings().cookie_file_path) == {"NID_AUT": AUT, "NID_SES": SES}
        assert AUT not in repository.get_setting(cookie_loader.SETTING_KEY), "암호화해서 저장"
        assert cookie_loader.SETTING_KEY in backup._SECRET_SETTING_KEYS, "백업에 넣지 않는다"
        # 18세 구독 작품이 있으면 그 작품으로 확인 — 거절(401)·연결 실패(503)면 기존 값 유지
        repository.upsert_new(title_id="846109", title="성인작", is_adult=True)
        for value, status in ((False, 401), (None, 503)):
            result["value"] = value
            r = await c.post(url, json={"nid_aut": "b" * 64, "nid_ses": SES}); assert r.status_code == status, r.text
        assert cookie_loader.load_saved_cookies()["NID_AUT"] == AUT
        result["value"] = True
        r = await c.post(url, json={"nid_aut": "b" * 64, "nid_ses": SES})
        assert r.status_code == 200 and r.json()["checked"] is True and calls[-1][0] == "846109", r.text
        assert cookie_loader.load_saved_cookies()["NID_AUT"] == "b" * 64
        assert r.json()["retrying"] == 0 and not started and not repository.list_download_queue(), "만료된 적이 없으면 다시 받지 않는다"
        # 만료 상태에서 새 쿠키를 저장하면 구독 중인 18세 작품만 바로 대기열에 넣는다. 거절된 쿠키로는 넣지 않는다
        repository.upsert_new(title_id="100", title="일반작", is_adult=False)
        repository.set_setting(cookie_health._SETTING_KEY_EXPIRED_NOTIFIED, "1")
        result["value"] = False
        r = await c.post(url, json={"nid_aut": "c" * 64, "nid_ses": SES}); assert r.status_code == 401 and not started
        result["value"] = True
        r = await c.post(url, json={"nid_aut": "c" * 64, "nid_ses": SES})
        assert r.json()["retrying"] == 1 and r.json()["expired"] is False and started == [1], r.text
        assert [q["title_id"] for q in repository.list_download_queue()] == ["846109"]
        # 삭제하면 쿠키 파일로 돌아간다
        with open(get_settings().cookie_file_path, "w") as f:
            json.dump({"cookies": [{"name": "NID_AUT", "value": "fa", "domain": ".naver.com"}, {"name": "NID_SES", "value": "fs", "domain": ".naver.com"}]}, f)
        r = await c.delete(url); assert r.json() == {"saved": True, "source": "file", "expired": False}, r.text
        assert cookie_loader.get_adult_cookies(get_settings().cookie_file_path) == {"NID_AUT": "fa", "NID_SES": "fs"}
        os.remove(get_settings().cookie_file_path)
        assert (await c.get(url)).json() == {"saved": False, "source": None, "expired": False}
asyncio.run(main())
print("ALL OK")


# 구독 창: 18세 작품 회차 목록이 막히면(쿠키 없음/만료) "잠시 뒤 다시"가 아니라 쿠키가 필요하다고 알린다
from types import SimpleNamespace as NS
from app import daily_plus, manual_download


async def blocked_analyze(*args, **kwargs):
    raise naver_api.NaverApiError("HTTP 401")


async def no_daily_plus(*args, **kwargs):
    return set()


async def adult_info(session, title_id, timeout):
    return NS(is_adult=True)

manual_download.analyze, daily_plus.current_ids, naver_api.fetch_title_info = blocked_analyze, no_daily_plus, adult_info


async def preview():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app), base_url="http://test") as c:
        r = await c.post("/api/workflow/preview", json={"platform": "naver", "title_id": "846109"})
        assert r.status_code == 401 and "네이버 로그인 쿠키" in r.json()["detail"], r.text
asyncio.run(preview())
print("PREVIEW OK")
