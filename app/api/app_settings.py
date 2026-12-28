"""일반 설정: 웹툰 뷰어 서버, 리포트 옵션, 카카오웹툰 관리 켜기, 공개 주소, 작가 자동 등록, 다운로드 폴더."""


import asyncio
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import aiohttp
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, StrictBool

from app import (
    auto_subscribe,
    download_roots,
    download_storage,
    repository,
)
from app import discord_config, download_pacing, kakao_page_download, list_alert, report_dispatch, viewer_scan, waitfree_sync
from app import cookie_health, cookie_loader, naver_api, viewer_connection, webtoon_server_client
from app.file_utils import remove_forbidden_str, remove_forbidden_str_kakao
from app.config import get_settings
from app.path_guard import PathOutsideRootError
from app.db import write_transaction
from app.repository.settings import set_settings
from app.scheduler import download_job

from app.api.common import (
    _is_author_auto_register_enabled,
)


log = logging.getLogger(__name__)

router = APIRouter()



class DownloadRootsIn(BaseModel):
    naver: str = ""
    kakao: str = ""


def _download_roots_state() -> dict:
    """설정 화면에 플랫폼별 기본값과 실제 다운로드 경로를 반환한다."""
    settings = get_settings()
    naver_effective, kakao_effective = download_roots.naver_root(settings), download_roots.kakao_root(settings)
    return {
        # base: 컨테이너에 마운트된 다운로드 폴더(폴더 찾아보기의 출발점), host_path: 호스트 쪽 실제 경로(알 때만)
        "base": settings.download_root, "host_path": settings.webtoon_download_host_path,
        "viewer_bound": download_roots.viewer_download_root("naver", settings) is not None,
        "naver": {
            "path": repository.get_setting(download_roots.NAVER_ROOT_SETTING_KEY) or "", "effective": naver_effective,
            "effective_host": download_roots.host_path_of(naver_effective, settings), "default": download_roots.naver_default(settings),
        },
        "kakao": {
            "path": repository.get_setting(kakao_page_download.DOWNLOAD_ROOT_SETTING_KEY) or "", "effective": kakao_effective,
            "effective_host": download_roots.host_path_of(kakao_effective, settings), "default": download_roots.kakao_default(settings),
        },
    }


def _validate_download_folder(raw_path: str, platform: str, settings) -> str:
    """Confirm a writable existing folder and the viewer mount when integrated."""
    path = raw_path.strip()
    watched_root = download_roots.viewer_download_root(platform, settings)
    if not path and watched_root is None:
        return ""
    folder = Path(path) if path else watched_root
    if not folder.is_absolute():
        raise HTTPException(status_code=400, detail="절대 경로로 입력해주세요(예: /webtoon_download_kakao).")
    if watched_root is not None:
        problem = download_roots.download_root_problem(platform, settings, path=folder)
        if problem:
            raise HTTPException(400, problem)
    if not folder.is_dir():
        raise HTTPException(
            status_code=400,
            detail="그 폴더가 없습니다. 컨테이너에 마운트한 경로가 맞는지 확인해주세요(마운트 안 된 경로를 만들면 컨테이너 안에만 저장돼서 자동으로 만들지 않습니다).",
        )
    try:
        with tempfile.NamedTemporaryFile(dir=folder):
            pass
    except OSError as e:
        raise HTTPException(status_code=400, detail="그 폴더에 파일을 쓸 수 없습니다. 권한을 확인해주세요.") from e
    return path


@router.get("/settings/download-roots")
async def get_download_roots():
    state = await asyncio.to_thread(_download_roots_state)
    naver, kakao = await asyncio.gather(*(download_storage.capacity(state[kind]["effective"]) for kind in ("naver", "kakao")))
    state["naver"]["storage"], state["kakao"]["storage"] = naver, kakao
    return state


@router.get("/settings/download-storage")
async def get_download_storage(kind: Literal["naver", "kakao"] = "naver", path: str | None = Query(default=None, max_length=4096)):
    """Current configured folder or a base-relative picker draft; never saves settings."""
    settings = get_settings()
    if path is None:
        state = await asyncio.to_thread(_download_roots_state)
        return {"storage": await download_storage.capacity(state[kind]["effective"])}
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts or "\x00" in path:
        raise HTTPException(status_code=400, detail="잘못된 경로입니다.")
    target = str(Path(settings.download_root) / relative)
    try:
        result = await download_storage.capacity(target, allowed_root=settings.download_root)
    except PathOutsideRootError as error:
        raise HTTPException(status_code=400, detail="잘못된 경로입니다.") from error
    return {"storage": result}


@router.post("/settings/download-roots")
async def set_download_roots(payload: DownloadRootsIn):
    """네이버/카카오페이지 다운로드 폴더. 폴더를 바꿔도 이미 받은 파일을 옮기지는 않는다(옮기는 건 사용자가 직접). 웹툰 유형
    아카이빙 대상은 실행할 때 새 폴더를 보고, 폴더 유형 대상/일괄 이동은 "다운로드 폴더"(네이버)와 "카카오페이지 다운로드
    폴더"를 각각 고를 수 있다."""
    settings = get_settings()
    naver, kakao = await asyncio.to_thread(
        lambda: (_validate_download_folder(payload.naver, "naver", settings),
                 _validate_download_folder(payload.kakao, "kakao", settings))
    )
    await asyncio.to_thread(set_settings, {
        download_roots.NAVER_ROOT_SETTING_KEY: naver or None,
        kakao_page_download.DOWNLOAD_ROOT_SETTING_KEY: kakao or None,
    })
    return await get_download_roots()


class AuthorAutoRegisterOut(BaseModel):
    enabled: bool


class AuthorAutoRegisterIn(BaseModel):
    enabled: bool


@router.get("/settings/author-auto-register", response_model=AuthorAutoRegisterOut)
async def get_author_auto_register():
    """구독할 때 그 작품 작가를 '등록된 작가'로 자동 등록할지 여부. 태그는 이 기능이
    없다 — 애초에 태그는 구독 시점에 자동 등록되는 개념 자체가 없기 때문(작가만 해당)."""
    enabled = await asyncio.to_thread(_is_author_auto_register_enabled)
    return AuthorAutoRegisterOut(enabled=enabled)


@router.post("/settings/author-auto-register", response_model=AuthorAutoRegisterOut)
async def set_author_auto_register(payload: AuthorAutoRegisterIn):
    await asyncio.to_thread(
        repository.set_setting, "auto_register_author_on_subscribe", None if payload.enabled else "0"
    )
    return await get_author_auto_register()


class AutoSubscribeSetting(BaseModel):
    enabled: StrictBool


class AutoSubscribeInput(AutoSubscribeSetting):
    scope: dict | None = None


@router.get("/settings/auto-subscribe-scope")
async def get_auto_subscribe_scope():
    return await asyncio.to_thread(auto_subscribe.scope_config)


@router.get("/settings/auto-subscribe", response_model=AutoSubscribeSetting)
async def get_auto_subscribe():
    return AutoSubscribeSetting(enabled=await asyncio.to_thread(auto_subscribe.is_enabled))


@router.post("/settings/auto-subscribe", response_model=AutoSubscribeSetting)
async def set_auto_subscribe(payload: AutoSubscribeInput):
    try:
        await asyncio.to_thread(auto_subscribe.set_config, payload.enabled, payload.scope)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return await get_auto_subscribe()


class DownloadPacingOut(BaseModel):
    max_new_episodes_per_title: int  # 지금 쓰는 값(저장한 값이 있으면 그 값, 없으면 기본값)
    batch_rest_minutes: float
    default_max_new_episodes_per_title: int  # 환경변수 기본값 — "기본값으로" 버튼과 안내에 쓴다
    default_batch_rest_minutes: float
    customized: bool  # 설정 화면에서 바꾼 값이 있는지


class DownloadPacingIn(BaseModel):
    max_new_episodes_per_title: int
    batch_rest_minutes: float


def _download_pacing_out() -> DownloadPacingOut:
    settings = get_settings()
    cap, rest = download_pacing.limits(settings)
    return DownloadPacingOut(
        max_new_episodes_per_title=cap, batch_rest_minutes=rest,
        default_max_new_episodes_per_title=settings.max_new_episodes_per_title, default_batch_rest_minutes=settings.batch_rest_minutes,
        customized=download_pacing.is_customized(),
    )


@router.get("/settings/download-pacing", response_model=DownloadPacingOut)
async def get_download_pacing():
    """자동 다운로드의 속도 조절 값 — 작품당 한 번에 받을 회차와 배치 사이 쉬는 시간(네이버/카카오페이지 공통)."""
    return await asyncio.to_thread(_download_pacing_out)


@router.post("/settings/download-pacing", response_model=DownloadPacingOut)
async def set_download_pacing(payload: DownloadPacingIn):
    problem = download_pacing.validate(payload.max_new_episodes_per_title, payload.batch_rest_minutes)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    await asyncio.to_thread(download_pacing.save, payload.max_new_episodes_per_title, payload.batch_rest_minutes)
    return await asyncio.to_thread(_download_pacing_out)


@router.delete("/settings/download-pacing", response_model=DownloadPacingOut)
async def reset_download_pacing():
    """설정 화면에서 바꾼 값을 지우고 기본값으로 되돌린다."""
    await asyncio.to_thread(download_pacing.reset)
    return await asyncio.to_thread(_download_pacing_out)


class RentalTicketAutoUseOut(BaseModel):
    enabled: bool


class RentalTicketAutoUseIn(BaseModel):
    enabled: bool


@router.get("/settings/kakao-rental-ticket-auto-use", response_model=RentalTicketAutoUseOut)
async def get_kakao_rental_ticket_auto_use():
    """자동 다운로드에서 보유한 카카오페이지 일반 대여권을 쓸지 여부(기본 꺼짐). 켜면 기다무로 못 여는 회차를 그 작품의 보유 대여권 수까지 연다."""
    return RentalTicketAutoUseOut(enabled=await asyncio.to_thread(repository.is_kakao_rental_ticket_auto_use_enabled))


@router.post("/settings/kakao-rental-ticket-auto-use", response_model=RentalTicketAutoUseOut)
async def set_kakao_rental_ticket_auto_use(payload: RentalTicketAutoUseIn):
    await asyncio.to_thread(repository.set_setting, repository.KAKAO_RENTAL_AUTO_USE_KEY, "1" if payload.enabled else None)
    return await get_kakao_rental_ticket_auto_use()


class QuietHourModel(BaseModel):
    start_hour: int
    start_minute: int
    end_hour: int
    end_minute: int
    days: list[str] = []  # 시작하는 날 기준 요일(비어 있으면 매일)


class ReportSettingsModel(BaseModel):
    quiet_hours: list[QuietHourModel] = []  # 발송하지 않는 시간(겹치면 저장할 때 오류)
    batch_minutes: int = report_dispatch.DEFAULT_BATCH_MINUTES  # 다운로드가 끝난 뒤 새 다운로드가 없을 때까지 모으는 시간(0이면 바로)


def _report_settings() -> dict:
    return {"quiet_hours": report_dispatch.get_quiet_hours(), "batch_minutes": report_dispatch.get_batch_minutes()}


@router.get("/settings/report", response_model=ReportSettingsModel)
async def get_report_settings():
    """다운로드 리포트 발송 설정 — 발송하지 않는 시간과 모으는 시간(N분)."""
    return await asyncio.to_thread(_report_settings)


@router.post("/settings/report", response_model=ReportSettingsModel)
async def set_report_settings(payload: ReportSettingsModel):
    def _save() -> dict:
        updates = {}
        if "quiet_hours" in payload.model_fields_set:
            updates[report_dispatch.QUIET_KEY] = json.dumps(report_dispatch.parse_quiet_hours([q.model_dump() for q in payload.quiet_hours]), ensure_ascii=False)
        if "batch_minutes" in payload.model_fields_set:
            if not 0 <= payload.batch_minutes <= report_dispatch.MAX_BATCH_MINUTES:
                raise ValueError(f"모으는 시간은 0~{report_dispatch.MAX_BATCH_MINUTES}분이어야 합니다(0이면 바로 보냅니다).")
            updates[report_dispatch.BATCH_KEY] = str(payload.batch_minutes)
        if updates:
            with write_transaction() as conn:
                conn.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", updates.items())
        return _report_settings()

    try:
        return await asyncio.to_thread(_save)
    except ValueError as e:  # 시각/요일이 잘못됐거나 구간이 겹침 — 사람이 읽을 이유가 그대로 담겨 있다
        raise HTTPException(status_code=422, detail=str(e)) from e


class ViewerScanIn(BaseModel):
    enabled: bool
    token: str | None = None  # 안 보내거나 비어 있으면 기존 토큰 유지
    clear_token: bool = False
    max_wait_minutes: int = viewer_scan.DEFAULT_MAX_WAIT_MINUTES


class ViewerScanOut(BaseModel):
    enabled: bool
    token_set: bool  # 토큰 값은 돌려주지 않는다
    max_wait_minutes: int
    ready: bool  # 켜져 있고 뷰어 서버 주소와 토큰이 있어서 실제로 스캔을 시킬 수 있다


def _viewer_scan_settings() -> ViewerScanOut:
    return ViewerScanOut(enabled=viewer_scan.is_enabled(), token_set=bool(viewer_scan.get_token()), max_wait_minutes=viewer_scan.get_max_wait_minutes(), ready=viewer_scan.is_ready())


@router.get("/settings/viewer-scan", response_model=ViewerScanOut)
async def get_viewer_scan_settings():
    """다운로드 뒤 웹툰 뷰어 서버에 스캔을 시킬지(기본 꺼짐), 뷰어 연동 토큰, 스캔이 끝나기를 기다리는 최대 시간."""
    return await asyncio.to_thread(_viewer_scan_settings)


@router.post("/settings/viewer-scan", response_model=ViewerScanOut)
async def set_viewer_scan_settings(payload: ViewerScanIn):
    token = "" if payload.clear_token else (payload.token or None)
    try:
        await asyncio.to_thread(viewer_scan.set_config, enabled=payload.enabled, token=token, max_wait_minutes=payload.max_wait_minutes)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return await asyncio.to_thread(_viewer_scan_settings)


class WaitfreeSyncIn(BaseModel):
    enabled: bool


class WaitfreeSyncOut(BaseModel):
    enabled: bool


class WaitfreeScheduleItem(BaseModel):
    title_id: int
    title: str
    next_at: str  # 서버가 알려 준 다음 충전 시각(UTC ISO)
    due_at: str  # 이 작품을 받기 시작하는 시각 = 충전 시각 + 작품마다 정해진 30~120초(UTC ISO)
    waitfree_left: int | None = None  # 기다무로 열어야 하는 남은 회차 수(아직 다운로드로 세지 않았으면 None)
    rental_left: int | None = None  # 대여권으로 받아야 하는 남은 회차 수
    last_at: str | None = None  # 마지막 기다무 회차를 받는 시각(UTC ISO) — 남은 회차나 충전 주기를 모르면 None


class WaitfreeScheduleOut(BaseModel):
    enabled: bool
    items: list[WaitfreeScheduleItem]


@router.get("/settings/waitfree-sync", response_model=WaitfreeSyncOut)
async def get_waitfree_sync():
    """"기다무 충전 시각에 맞춰 자동 다운로드" 옵션(기본 꺼짐). 켜면 정기 다운로드는 충전 시각 전인 기다무 작품을 건너뛰고, 충전 시각이 되면 그 작품만 받는다."""
    return WaitfreeSyncOut(enabled=await asyncio.to_thread(waitfree_sync.is_enabled))


@router.post("/settings/waitfree-sync", response_model=WaitfreeSyncOut)
async def set_waitfree_sync(payload: WaitfreeSyncIn, request: Request):
    await asyncio.to_thread(waitfree_sync.set_enabled, payload.enabled)
    scheduler = getattr(request.app.state, "scheduler", None)  # 시작 전(테스트 등)에는 없다 — 시작할 때 옵션대로 등록된다
    if scheduler is not None:
        from app.scheduler.schedule import apply_waitfree_job  # 순환 임포트를 피하려고 함수 안에서

        apply_waitfree_job(scheduler)
    return await get_waitfree_sync()


@router.get("/waitfree/schedule", response_model=WaitfreeScheduleOut)
async def get_waitfree_schedule():
    """다운로드 예정 목록 — 구독 중이고 충전 시각을 아는 카카오 작품을 받기 시작하는 시각 순으로(서버에 요청하지 않고 저장된 값만 읽는다)."""
    return WaitfreeScheduleOut(enabled=await asyncio.to_thread(waitfree_sync.is_enabled), items=await asyncio.to_thread(waitfree_sync.schedule_view))


class WebtoonServerUrlOut(BaseModel):
    webtoon_server_url: str
    integrated: bool | None = None
    read_only: bool | None = None


class WebtoonServerUrlIn(BaseModel):
    webtoon_server_url: str


@router.get("/settings/webtoon-server", response_model=WebtoonServerUrlOut, response_model_exclude_none=True)
async def get_webtoon_server_url():
    """리포트에 '바로가기' 링크를 붙일 때 조회할 별도 웹툰 뷰어 서버 주소.
    비워두면 링크 없이 제목만 나열한다."""
    if viewer_connection.integrated():
        return WebtoonServerUrlOut(webtoon_server_url=viewer_connection.public_path(), integrated=True, read_only=True)
    value = await asyncio.to_thread(repository.get_setting, "webtoon_server_url")
    return WebtoonServerUrlOut(webtoon_server_url=value or "")


@router.post("/settings/webtoon-server", response_model=WebtoonServerUrlOut, response_model_exclude_none=True)
async def set_webtoon_server_url(payload: WebtoonServerUrlIn):
    if viewer_connection.integrated():
        raise HTTPException(409, "통합 뷰어 주소는 서버에서 관리합니다. 기존 저장 주소는 유지됩니다.")
    await asyncio.to_thread(
        repository.set_setting, "webtoon_server_url", payload.webtoon_server_url.strip() or None
    )
    return await get_webtoon_server_url()


class UnregisteredNewEpisodesSettingOut(BaseModel):
    enabled: bool


class UnregisteredNewEpisodesSettingIn(BaseModel):
    enabled: bool


class ListAlertTimeIn(BaseModel):
    time: str | None = None  # "HH:MM" — 비우면(null) 정한 시각을 지운다


class ListAlertSettingOut(BaseModel):
    time: str | None  # 사용자가 정한 발송 시각(없으면 null)
    default_time: str  # 정한 시각도 발송하지 않는 시간도 없을 때 쓰는 기본 시각
    discord_configured: bool  # 디스코드 웹훅이 설정돼 있다(이 설정은 그때만 화면에 나온다)
    quiet_hours_set: bool  # 발송하지 않는 시간이 하나라도 있다(있으면 그 시간이 끝난 뒤 첫 리포트에 같이 나간다 — 정한 시각을 유지하기로 한 경우만 그 시각)
    mode: str  # 지금 적용되는 방식: "time"(정한/기본 시각에 단독) 또는 "quiet"(발송하지 않는 시간이 끝난 뒤)


def _list_alert_setting() -> dict:
    return {
        "time": list_alert.get_time(), "default_time": list_alert.DEFAULT_TIME, "discord_configured": bool(discord_config.get_webhook_url()),
        "quiet_hours_set": bool(report_dispatch.get_quiet_hours()), "mode": list_alert.plan(datetime.now(timezone.utc)).mode,
    }


@router.get("/settings/list-alert", response_model=ListAlertSettingOut)
async def get_list_alert_setting():
    """웹툰 전체목록 알림(신규 웹툰 + 새 에피소드)의 발송 시각과, 화면이 시각 입력칸을 보일지 판단하는 값."""
    return await asyncio.to_thread(_list_alert_setting)


@router.post("/settings/list-alert", response_model=ListAlertSettingOut)
async def set_list_alert_setting(payload: ListAlertTimeIn):
    try:
        await asyncio.to_thread(list_alert.set_time, payload.time)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return await asyncio.to_thread(_list_alert_setting)


@router.get("/settings/report-unregistered-new-episodes", response_model=UnregisteredNewEpisodesSettingOut)
async def get_unregistered_new_episodes_setting():
    """다운로드 리포트의 '미등록 웹툰 중 새 에피소드' 섹션 on/off. 값이 아직 없으면
    (기존 사용자 등) 기본은 켜짐 — 이미 나가고 있던 섹션이라 꺼진 채로 조용히
    사라지면 오히려 놓친 것처럼 보일 수 있어서."""
    value = await asyncio.to_thread(repository.get_setting, "report_unregistered_new_episodes_enabled")
    return UnregisteredNewEpisodesSettingOut(enabled=value != "0")


@router.post("/settings/report-unregistered-new-episodes", response_model=UnregisteredNewEpisodesSettingOut)
async def set_unregistered_new_episodes_setting(payload: UnregisteredNewEpisodesSettingIn):
    await asyncio.to_thread(
        repository.set_setting, "report_unregistered_new_episodes_enabled", "1" if payload.enabled else "0"
    )
    return await get_unregistered_new_episodes_setting()


class KakaoWebtoonsEnabledOut(BaseModel):
    enabled: bool


class KakaoWebtoonsEnabledIn(BaseModel):
    enabled: bool


@router.get("/settings/kakao-webtoons-enabled", response_model=KakaoWebtoonsEnabledOut)
async def get_kakao_webtoons_enabled_setting():
    """카카오웹툰 관리(웹툰 전체목록에 표시 + 다운로드 리포트에 새 에피소드 포함) 전체
    on/off. 새로 만든 기능이라 기존 사용자에게 예고 없이 끼어들면 안 되니, 값이
    아직 없으면 기본은 꺼짐."""
    value = await asyncio.to_thread(repository.get_setting, "kakao_webtoons_enabled")
    return KakaoWebtoonsEnabledOut(enabled=value == "1")


@router.post("/settings/kakao-webtoons-enabled", response_model=KakaoWebtoonsEnabledOut)
async def set_kakao_webtoons_enabled_setting(payload: KakaoWebtoonsEnabledIn):
    await asyncio.to_thread(repository.set_setting, "kakao_webtoons_enabled", "1" if payload.enabled else "0")
    return await get_kakao_webtoons_enabled_setting()


class AppPublicBaseUrlOut(BaseModel):
    app_public_base_url: str


class AppPublicBaseUrlIn(BaseModel):
    app_public_base_url: str


@router.get("/settings/app-public-base-url", response_model=AppPublicBaseUrlOut)
async def get_app_public_base_url():
    """이 앱을 바깥에서 접속할 때 쓰는 주소(예: https://webtoon.murian.ddnsfree.com).
    다운로드 리포트의 '목록 제외' 같은, 디스코드에서 눌러서 이 앱의 API를 호출하는
    링크를 만들 때 필요하다 — 컨테이너 안에서는 자기 자신의 외부 주소를 알 방법이
    없어서 직접 설정해줘야 한다. 비워두면 그런 링크 없이 하던 대로 동작한다."""
    value = await asyncio.to_thread(repository.get_setting, "app_public_base_url")
    return AppPublicBaseUrlOut(app_public_base_url=value or "")


@router.post("/settings/app-public-base-url", response_model=AppPublicBaseUrlOut)
async def set_app_public_base_url(payload: AppPublicBaseUrlIn):
    await asyncio.to_thread(
        repository.set_setting, "app_public_base_url", payload.app_public_base_url.strip().rstrip("/") or None
    )
    return await get_app_public_base_url()


@router.get("/webtoon-server/lookup")
async def lookup_webtoon_server_reader_url(title: str, platform: str = "naver"):
    """구독중인 웹툰 카드의 '뷰어에서 보기' 아이콘이 누르는 순간(또는 배경에서 존재
    여부를 확인할 때) 호출한다 — 매번 최신 상태를 물어보는 게 목적이라, 캐시하지
    않고 그때그때 webtoon-server에 직접 조회한다. 뷰어는 실제 디스크 폴더명(':' 등
    금지문자가 치환된 이름) 기준으로 매칭하는데, 그 치환 규칙이 플랫폼마다 다르다 —
    네이버는 이 앱이 직접 받아서 전각 콜론(예: "제목 : 부제" → "제목 ： 부제")으로,
    카카오는 사용자가 쓰는 별도 도구가 받아서 밑줄(예: "제목 : 부제" → "제목_ 부제")로
    치환한다(둘 다 실제로 확인됨). 원본 제목이 아니라 그 치환을 거친 이름으로
    조회해야 한다 — remove_forbidden_str/remove_forbidden_str_kakao 참고."""
    configured = await asyncio.to_thread(repository.get_setting, "webtoon_server_url")
    server_url = viewer_connection.internal_base(configured)
    if not server_url:
        return {"url": None}
    settings = get_settings()
    safe_title = remove_forbidden_str_kakao(title) if platform == "kakao" else remove_forbidden_str(title)
    async with aiohttp.ClientSession() as session:
        url = await webtoon_server_client.fetch_reader_url(
            session, server_url, safe_title, settings.request_timeout_seconds, platform=platform
        )
    return {"url": url}


# ── 네이버 로그인 쿠키(18세 작품용) ─────────────────────────────

class NaverLoginIn(BaseModel):
    nid_aut: str
    nid_ses: str


def _naver_login_status() -> dict:
    if cookie_loader.load_saved_cookies():
        return {"saved": True, "source": "settings", "expired": cookie_health.login_expired()}
    file_cookies = cookie_loader.load_naver_auth_cookies(get_settings().cookie_file_path)
    saved = "NID_AUT" in file_cookies and "NID_SES" in file_cookies
    return {"saved": saved, "source": "file" if file_cookies else None, "expired": saved and cookie_health.login_expired()}


@router.get("/settings/naver-login")
async def get_naver_login():
    return await asyncio.to_thread(_naver_login_status)


@router.post("/settings/naver-login")
async def set_naver_login(payload: NaverLoginIn):
    aut, ses = payload.nid_aut.strip(), payload.nid_ses.strip()
    if len(aut) < 20 or len(ses) < 20 or any(c.isspace() or c in ";=" for c in aut + ses):
        raise HTTPException(400, "NID_AUT·NID_SES 값을 각각 그대로 붙여넣어주세요(값만, 이름·세미콜론 없이).")
    adult = [w for w in await asyncio.to_thread(repository.list_by_status, repository.STATUS_ACTIVE) if w.is_adult]
    checked = False
    if adult:
        async with aiohttp.ClientSession() as session:
            ok = await naver_api.check_adult_access(session, adult[0].title_id, {"NID_AUT": aut, "NID_SES": ses},
                                                    get_settings().request_timeout_seconds)
        if ok is False:
            raise HTTPException(401, "이 쿠키로 18세 작품을 열지 못했습니다. 기존 쿠키는 그대로 둡니다.")
        if ok is None:
            raise HTTPException(503, "네이버 연결을 확인하지 못했습니다. 기존 쿠키는 그대로 둡니다. 잠시 뒤 다시 시도해주세요.")
        checked = True
    was_expired = await asyncio.to_thread(cookie_health.login_expired)
    await asyncio.to_thread(cookie_loader.save_cookies, aut, ses)
    await asyncio.to_thread(cookie_health.clear_expired)
    # 만료로 막혀 있던 18세 작품은 다음 예약을 기다리지 않고 바로 받는다
    retrying = 0
    for webtoon in adult if was_expired else ():
        if download_job.title_running("naver", webtoon.title_id):
            continue
        try:
            await asyncio.to_thread(repository.enqueue_download, "naver", webtoon.title_id, webtoon.title)
            retrying += 1
        except ValueError:
            pass  # 이미 대기열에 있거나 그사이 구독이 해제됨
    if retrying:
        download_job.start_queued_downloads()
    return {**await asyncio.to_thread(_naver_login_status), "checked": checked, "retrying": retrying}


@router.delete("/settings/naver-login")
async def delete_naver_login():
    await asyncio.to_thread(cookie_loader.delete_saved_cookies)
    return await asyncio.to_thread(_naver_login_status)
