"""네이버 로그인 쿠키 주기 확인(app/naver_session_refresh.py) — 거절되면 만료 표시, 새 쿠키를 받으면 확인 후 저장, 연결 실패나 확인 중 교체는 무시."""
import asyncio
from http.cookies import SimpleCookie

from yarl import URL

from app import cookie_health, cookie_loader, db, naver_api, repository
from app.naver_session_refresh import run_naver_session_job
db.get_connection()

OLD, NEW = "s" * 300, "n" * 300
calls = []


def check(results, set_cookie=None, during=None):
    """results를 차례로 돌려주고, 첫 요청에서 네이버가 set_cookie를 내려준 것처럼 실제 jar에 넣는다."""
    calls.clear()
    async def fake(session, title_id, cookies, timeout):
        calls.append(cookies)
        if len(calls) == 1:
            if set_cookie:
                session.cookie_jar.update_cookies(SimpleCookie(set_cookie), URL("https://comic.naver.com/"))
            if during: during()
        return results[len(calls) - 1]
    naver_api.check_adult_access = fake
    asyncio.run(run_naver_session_job())

saved = lambda: cookie_loader.load_saved_cookies()["NID_SES"]
renew = f"NID_SES={NEW}; Domain=.naver.com; Path=/"
cookie_loader.save_cookies("a" * 64, OLD)

check([True]); assert not calls, "18세 구독이 없으면 요청하지 않는다"
repository.upsert_new(title_id="846109", title="성인작", is_adult=True)

check([None]); assert not cookie_health.login_expired(), "연결 실패는 만료가 아니다"
check([False], "NID_SES=expired; Domain=.naver.com; Path=/; expires=Wed, 02 Jun 1999 00:00:00 GMT")
assert cookie_health.login_expired() and saved() == OLD, "거절되면 만료 표시, 쿠키는 그대로"
check([None]); assert cookie_health.login_expired(), "연결 실패로 만료 표시를 지우지 않는다"
check([True]); assert not cookie_health.login_expired() and saved() == OLD and len(calls) == 1
check([True, False], renew); assert saved() == OLD and len(calls) == 2, "확인되지 않은 새 쿠키는 저장하지 않는다"
check([True, True], renew); assert saved() == NEW and calls[1] == {"NID_AUT": "a" * 64, "NID_SES": NEW}
check([False], during=lambda: cookie_loader.save_cookies("b" * 64, OLD))
assert not cookie_health.login_expired() and saved() == OLD, "확인 중 바뀐 쿠키에 옛 결과를 적용하지 않는다"
print("ALL OK")
