"""네이버 로그인 쿠키(18세 작품용)를 주기적으로 확인하고, 네이버가 새 쿠키를 주면 저장한다.

카카오페이지와 달리 네이버에는 갱신 전용 주소가 없다 — 살아 있는 세션의 응답에 새 NID_* 쿠키가 실려 올 때만 이어받을 수 있고,
이미 거절된 쿠키는 되살릴 수 없으므로 만료 표시만 남긴다(app/cookie_health.py)."""

import logging

import aiohttp

from app import cookie_health, cookie_loader, naver_api, repository
from app.config import get_settings

log = logging.getLogger(__name__)

CHECK_INTERVAL_HOURS = 3


async def run_naver_session_job() -> None:
    settings = get_settings()
    adult = next((w for w in repository.list_by_status(repository.STATUS_ACTIVE) if w.is_adult), None)
    cookies = cookie_loader.get_adult_cookies(settings.cookie_file_path)
    if adult is None or not cookies:
        return  # 확인할 18세 작품이나 쿠키가 없으면 요청하지 않는다
    timeout = settings.request_timeout_seconds
    async with aiohttp.ClientSession() as session:
        alive = await naver_api.check_adult_access(session, adult.title_id, cookies, timeout)
        # 확인하는 동안 사용자가 쿠키를 바꿨으면 이 결과는 옛 쿠키의 것이라 버린다
        if alive is None or cookie_loader.get_adult_cookies(settings.cookie_file_path) != cookies:
            return
        tracker = cookie_health.AdultFetchTracker()
        tracker.record(1 if alive else 0)
        await cookie_health.finalize_and_notify(session, tracker)
        if not alive:
            return
        # 요청에 직접 넣은 쿠키는 jar에 남지 않으므로, jar의 NID_*는 네이버가 새로 준 값이다
        renewed = {**cookies, **{c.key: c.value for c in session.cookie_jar if c.key in cookies and c.value}}
    if renewed == cookies:
        return
    async with aiohttp.ClientSession() as session:
        verified = await naver_api.check_adult_access(session, adult.title_id, renewed, timeout)
    if verified and cookie_loader.get_adult_cookies(settings.cookie_file_path) == cookies:
        cookie_loader.save_cookies(renewed["NID_AUT"], renewed["NID_SES"])
        log.info("네이버 로그인 쿠키를 새 값으로 갱신했습니다")
