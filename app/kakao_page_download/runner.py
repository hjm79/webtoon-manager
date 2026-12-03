"""카카오페이지 다운로드 실행 — 회차 하나 받기, 자동(번호순)/수동 다운로드, 기다무/대여권, info.xml/표지 쓰기.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import comicinfo, kakao_cover, kakao_records, repository, waitfree_sync, subscription_scope, workflow_progress
from app.kakao_authors import split_authors
from app.kakao_filters import EXCLUDED_MESSAGE, is_excluded_title
from app.metadata_zip import COVER_MISSING, MetadataBundle
from app.repository import waitfree_receipts

from app.kakao_page_download.client import (
    KakaoPageClient,
)
from app.kakao_page_download.models import (
    DownloadPlan,
    Episode,
    ExistingFile,
    IMAGE_CONCURRENCY,
    RunResult,
    SavedFile,
    SelectedResult,
    TicketInfo,
    WaitFreeAccess,
    _image_extension,
    count_remaining_locked,
    episode_zip_name,
    plan_by_folder_rules,
    read_zip_identity,
    rental_eligible,
    scan_existing_files,
    series_folder,
    waitfree_supported,
    zip_identity_comment,
)

log = logging.getLogger(__name__)

# ── 받기 ─────────────────────────────────────────────────────────────────

def _failure_note(client) -> str:
    """받기 실패 로그 줄 뒤에 붙일 원인(없으면 빈 문자열)."""
    reason = getattr(client, "last_failure", None)
    return f" · 원인: {reason}" if reason else ""


async def download_episode(client: KakaoPageClient, series_id: int, episode: Episode, folder: Path) -> Path | None:
    """회차 하나를 zip으로 저장하고 경로를 돌려준다. 이미지 목록을 못 받거나 이미지가 하나라도 안 받히면
    아무것도 남기지 않고 None — 일부만 담긴 zip이 있으면 다음에 "이미 받은 회차"로 오인하기 때문이다.
    zip은 임시 이름으로 완성한 뒤 한 번에 이름을 바꿔서, 도중에 끊겨도 반쪽짜리가 남지 않는다.
    다시 받기는 같은 작품·상품 ID로 확인된 ZIP만 교체한다. 숫자만 같은 파일은 보존한다."""
    client.last_failure = None
    urls = await client.viewer_image_urls(series_id, episode.product_id)
    if not urls:
        if hasattr(client, 'raise_if_unavailable'):
            client.raise_if_unavailable()
        return None

    # 첫 이미지로 먼저 확인한다. 서명된 주소가 안 먹으면(만료/무효) 주소를 새로 받아서 한 번 더 해 보고, 그래도 안 되면 나머지 수백
    # 장을 헛되이 요청하지 않고 바로 실패로 끝낸다.
    first = await client.download_image(urls[0])
    if first is None:
        urls = await client.viewer_image_urls(series_id, episode.product_id) or urls
        first = await client.download_image(urls[0])
        if first is None:
            return None

    semaphore = asyncio.Semaphore(IMAGE_CONCURRENCY)

    async def _one(url: str):
        async with semaphore:
            return await client.download_image(url)

    tasks = [asyncio.create_task(_one(url)) for url in urls[1:]]
    try:
        images = [first, *await asyncio.gather(*tasks)]
    finally:
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    if any(image is None for image in images):
        return None

    folder.mkdir(parents=True, exist_ok=True)
    identity = (series_id, episode.product_id)
    existing = scan_existing_files(folder)
    same_file = next((file for file in existing if (file.series_id, file.product_id) == identity), None)
    canonical = folder / episode_zip_name(episode.number, episode.subtitle)
    final_path = folder / same_file.name if same_file is not None else canonical
    part_path = None
    zero_fill = max(3, len(str(len(images))))
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".kakao-", suffix=".part", delete=False) as staged:
            part_path = Path(staged.name)
            with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.comment = zip_identity_comment(*identity)
                for index, (body, content_type) in enumerate(images, 1):
                    archive.writestr(f"{str(index).zfill(zero_fill)}{_image_extension(content_type, body)}", body)
            os.fchmod(staged.fileno(), 0o644)
        if read_zip_identity(final_path) == identity:
            os.replace(part_path, final_path)
        else:
            try:
                os.link(part_path, canonical)
                final_path = canonical
            except FileExistsError:
                # Publish without overwriting unrelated or unidentifiable existing files.
                final_path = canonical.with_stem(f"{canonical.stem} [kp-{series_id}-{episode.product_id}]")
                if read_zip_identity(final_path) == identity:
                    os.replace(part_path, final_path)
                else:
                    os.link(part_path, final_path)
    except Exception as e:
        log.error("카카오페이지 회차 저장 실패 (%s): %s", final_path, e)
        return None
    finally:
        if part_path is not None:
            part_path.unlink(missing_ok=True)
    kakao_records.record_download(series_id, episode.number, episode.product_id)
    subscription_scope.completed("kakao", series_id, episode.number, product_id=episode.product_id)
    return final_path


def _plan_for_run(series_id: int, series_item: dict, episodes: list[Episode], existing: list[ExistingFile], *, recovery_numbers=()) -> DownloadPlan:
    """자동 다운로드의 받을 회차 계획 — 폴더 규칙으로 한 번 정하고, 받은 회차 기록(기록이 없으면 폴더+아카이빙 이력으로 처음 만들고, 폴더를 비웠으면 버린다)이나
    "받지 않은 것으로" 기록한 회차가 있으면 그것을 반영해서 다시 정한다."""
    series_title = series_item.get("title") or ""
    plan = plan_by_folder_rules(episodes, existing, series_title, series_id=series_id)
    current_files = [file for file in existing if file.series_id in (None, series_id)]
    recorded = kakao_records.sync_before_planning(series_id, current_files, plan)
    pending = repository.get_kakao_pending_numbers(series_id)
    allowed = subscription_scope.allowed_kakao_numbers(series_id, episodes, reopen=pending)
    recovery = set(recovery_numbers)
    if allowed is not None:
        recovery &= allowed
    plan = kakao_records.plan_for_catalog(series_id, episodes, existing, series_title, recorded=recorded, pending=pending | recovery)
    if allowed is not None:
        # Scope admission is independent of the folder marker: an earlier failed selected
        # episode must remain eligible even when a later file already exists.
        choice = subscription_scope.get("kakao", series_id)
        initial = subscription_scope.pending_kakao_numbers(choice, episodes)
        if choice["mode"] == "all":
            initial |= allowed
        fresh = kakao_records.plan_for_catalog(series_id, episodes, existing, series_title, recorded=recorded, pending=pending | initial | recovery)
        plan = fresh
        plan.to_download = [ep for ep in plan.to_download if ep.number in allowed]
        plan.locked = [ep for ep in plan.locked if ep.number in allowed]
    progress = workflow_progress.snapshot()
    if progress["platform"] == "kakao" and progress["title_id"] == str(series_id):
        workflow_progress.update(total=max(progress["total"], progress["completed"] + len(plan.to_download)))
    return plan


async def _download_in_number_order(
    client: KakaoPageClient, series_id: int, result: RunResult, folder: Path, max_episodes: int, receipts: dict[int, str],
    on_progress=None, should_continue=None, *, recover_waitfree_only=False, on_published=None,
) -> None:
    """Recover existing grants before spending a new one. Download eligible episodes in catalog order."""
    plan = result.plan
    retryable = [ep for ep in (*plan.to_download, *plan.locked) if ep.product_id in receipts and not ep.hidden]
    recover_locked = [ep for ep in retryable if ep in plan.locked]
    waitfree_target = plan.locked[0] if plan.locked and result.waitfree_supported else None
    if not recover_waitfree_only and not retryable and (waitfree_target is None or waitfree_target.waitfree_blocked):
        waitfree_sync.forget(series_id)
    if retryable or recover_waitfree_only:
        waitfree_target = None  # The file recovery must not take another ticket in the same pass.
    locked = recover_locked if waitfree_target is None else [waitfree_target]
    readable = [ep for ep in plan.to_download if not recover_waitfree_only or ep.product_id in receipts]
    for episode in sorted([*readable, *locked], key=lambda e: e.number):
        if len(result.downloaded) >= max_episodes:
            break
        if should_continue is not None and not should_continue():
            break
        workflow_progress.episode(episode.number)
        receipt = episode.product_id in receipts
        source = "public_free" if episode.is_free else "waitfree" if receipt else "entitled"
        if episode in locked:
            access = await _waitfree_access(client, series_id, episode, receipt, should_continue)
            if access.state != "opened":
                if access.state == "checking" and result.waitfree_pending is None:
                    result.waitfree_pending = episode.number
                if on_progress and access.reason:
                    on_progress(f"{episode.number}번 회차: {access.reason} — 건너뜀")
                continue
            if access.used_now:
                source = "waitfree"
                result.ticket_used = episode.number
                if on_progress:
                    on_progress(f"{episode.number}번 회차를 기다무로 열었습니다")
            if should_continue is not None and not should_continue():
                break
        path = await download_episode(client, series_id, episode, folder)
        if path is None:
            result.failed = episode.number
            if on_progress:
                retry = ("기다무로 이미 열렸으니 대여 기간 안에 다음 실행에서 다시 받습니다" if source == "waitfree"
                         else "여기서 멈춥니다(다음에 이 회차부터 다시 시도)")
                on_progress(f"{episode.number}번 회차 받기 실패 — {retry}" + _failure_note(client))
            break
        result.downloaded.append(episode.number)
        result.downloaded_items.append((episode.number, episode.subtitle))
        on_published(episode, path, source)
        if receipt or source == "waitfree":
            waitfree_receipts.complete(series_id, episode.product_id)
        workflow_progress.downloaded()
        if on_progress:
            on_progress(f"{episode.number}번 회차 받음 ({path.name})")


async def run_download(
    client: KakaoPageClient, *, series_id: int, title: str | None, download_root: str, max_episodes: int, on_progress=None,
    use_rental_tickets: bool = False, should_continue=None, recover_waitfree_only: bool = False, on_saved=None,
) -> RunResult:
    """폴더 규칙(자동 다운로드용)으로 받을 회차를 정해 번호순으로 최대 max_episodes개 받는다(기다무로 여는 회차도 자기 번호 차례에). 실패하면 그 회차에서 멈춘다.
    폴더 이름은 title(있으면), 없으면 카카오페이지에 등록된 작품 제목을 쓴다."""
    stopped_reason = None

    def may_continue():
        nonlocal stopped_reason
        if stopped_reason is not None:
            return False
        if should_continue is None or should_continue():
            return True
        stopped_reason = "구독이 해제되어 추가 다운로드를 중단했습니다."
        return False

    if not may_continue():
        return RunResult([], [], None, DownloadPlan(mode="new_folder"), stopped_reason=stopped_reason)
    receipts = waitfree_receipts.for_series(series_id)
    if recover_waitfree_only and not receipts:
        return RunResult([], [], None, DownloadPlan(mode="new_folder"), title=title or "")
    listing = await client.list_episodes(series_id)
    if listing is None:
        if hasattr(client, 'raise_if_unavailable'):
            client.raise_if_unavailable()
        return RunResult([], [], None, DownloadPlan(mode="new_folder"), "회차 목록을 가져오지 못했습니다.")
    series_item, episodes = listing
    if is_excluded_title(series_item.get("title")):  # 제목에 "단행본"이 있는 작품은 받지 않는다(kakao_filters)
        return RunResult([], [], None, DownloadPlan(mode="new_folder"), EXCLUDED_MESSAGE)
    folder_title = title or series_item.get("title") or str(series_id)
    folder = series_folder(download_root, folder_title)
    existing = scan_existing_files(folder)
    if receipts:
        completed_products = {file.product_id for file in existing if file.series_id == series_id}
        completed_products.update(kakao_records.product_receipts(series_id))
        for product_id in receipts.keys() & completed_products:
            waitfree_receipts.complete(series_id, product_id)
        receipts = {product_id: state for product_id, state in receipts.items() if product_id not in completed_products}
    try:
        plan = _plan_for_run(series_id, series_item, episodes, existing,
                             recovery_numbers=(ep.number for ep in episodes if ep.product_id in receipts))
    except subscription_scope.KakaoRangeReviewRequired as exc:
        return RunResult([], [], None, DownloadPlan(mode="new_folder"), error=str(exc), title=folder_title)
    eligible = {ep.product_id for ep in (*plan.to_download, *plan.locked) if not ep.hidden}
    for product_id in receipts.keys() - eligible:
        waitfree_receipts.set_retry(series_id, product_id, None)
    result = RunResult([], [], None, plan, title=folder_title, finished=series_item.get("on_issue") == "N",
                       waitfree_supported=waitfree_supported(series_item), rental_skip_mode=use_rental_tickets)

    def record_saved(episode, path, source):
        saved = SavedFile(episode.number, episode.product_id, path.name, source)
        result.saved_files.append(saved)
        if on_saved is not None:
            on_saved(folder.name, saved.filename, saved.episode_number, saved.product_id, saved.source)

    await _download_in_number_order(client, series_id, result, folder, max_episodes, receipts, on_progress,
                                    should_continue=may_continue, recover_waitfree_only=recover_waitfree_only,
                                    on_published=record_saved)
    if not recover_waitfree_only and result.failed is None and use_rental_tickets and plan.locked and may_continue():
        # 설정에서 켠 경우: 기다무로 못 여는 잠긴 회차(기다무 대기·"N일 후 무료" 회차는 건너뜀)를 이 작품의 보유 대여권 수까지 번호순으로 열어 받는다.
        # 이미 받은 회차는 plan.locked에 없으므로(폴더/기록에 있으면 제외) 대여가 끝나 다시 잠겨 보이는 회차에 또 쓰는 일은 없다. 기다무로 막 연 회차는 뺀다.
        saved_products = {saved.product_id for saved in result.saved_files}
        candidates = [episode for episode in plan.locked if episode.product_id not in saved_products
                      and episode.number != result.waitfree_pending and episode.product_id not in receipts]
        result.rental_used, result.rental_remaining, result.failed = await _download_locked_with_rental(
            client, series_id, series_item, candidates, folder, result.downloaded, result.downloaded_items, max_episodes,
            on_progress, should_continue=may_continue,
            on_published=lambda ep, path: record_saved(ep, path, "rental_ticket"),
        )
    if not recover_waitfree_only:
        opened = {saved.episode_number for saved in result.saved_files} | ({result.waitfree_pending} if result.waitfree_pending is not None else set())
        _remember_remaining(client, series_id, series_item, plan, opened)
    if result.downloaded and may_continue():
        about = await client.fetch_about(series_id)
        if may_continue():
            await write_series_metadata(series_item, series_id, folder, on_progress, about)
    result.stopped_reason = stopped_reason
    return result


def _remember_remaining(client: KakaoPageClient, series_id: int, series_item: dict, plan: DownloadPlan, opened: set[int]) -> None:
    """이번 실행이 끝난 뒤 남은 잠긴 회차를 세어(기다무로 열 회차/대여권으로 받을 회차) 충전 주기와 함께 저장한다 — 설정의 다운로드 예정 목록에 보여 주려고.
    충전 주기는 작품 정보의 값을 우선하고, 없으면 이번 실행에서 이용권을 조회했을 때 받은 값(없으면 0 = 모름)."""
    waitfree_left, rental_left = count_remaining_locked(plan.locked, series_item, opened)
    period = int(series_item.get("waitfree_period_by_minute") or 0) or int(getattr(client, "last_waitfree_period_minutes", 0) or 0)
    repository.set_kakao_waitfree_remaining(series_id, waitfree_left, rental_left, period)


async def _waitfree_access(client, series_id, episode, receipt, should_continue=None) -> WaitFreeAccess:
    if receipt:
        return await client.check_waitfree_receipt(series_id, episode.product_id)
    if episode.waitfree_blocked or episode.hidden:
        return WaitFreeAccess("unavailable", "숨김 회차" if episode.hidden else "기다무로 열 수 없는 회차")
    info = await client.ticket_info(series_id)
    if info is None:
        if hasattr(client, 'raise_if_unavailable'):
            client.raise_if_unavailable()
        return WaitFreeAccess("unavailable", "기다무 이용권 상태를 확인하지 못했습니다")
    if not info.waitfree_ready:
        waitfree_sync.remember(series_id, info.waitfree_available_at)  # 아직 충전 전 — 서버가 알려 준 다음 충전 시각을 저장해 둔다(그 시각에 맞춰 받기/정기 다운로드 건너뛰기에 쓴다)
        charged = waitfree_sync.normalize(info.waitfree_available_at) if info.waitfree_available_at else None
        when = datetime.fromisoformat(charged).astimezone(timezone(timedelta(hours=9))).strftime("%m/%d %H:%M") if charged else "알 수 없음"
        return WaitFreeAccess("unavailable", f"기다무 충전 전(다음 충전 {when})")
    if should_continue is not None and not should_continue():
        return WaitFreeAccess("unavailable")
    access = await client.use_waitfree_ticket(series_id, episode.product_id, should_continue=should_continue)
    if access.used_now:
        waitfree_sync.remember(series_id, getattr(client, "last_waitfree_charged_at", None))
    return access


async def _download_locked_with_rental(
    client, series_id, series_item, locked, folder, downloaded, items, max_episodes, on_progress, should_continue=None,
    on_published=None,
) -> tuple[list[int], int | None, int | None]:
    """(대여권으로 연 회차 번호들, 남은 대여권 수 또는 None, 받기에 실패한 회차 번호 또는 None). 잠긴 회차를 번호순으로 보되, 기다무로 열 수 있는 회차(충전 대기)나
    "N일 후 무료" 회차는 기다리면 열리므로 건너뛰고(대여권을 쓰지 않는다), 기다무로 못 여는 회차에만 쓴다. 대여권을 못 쓰거나 사용이 거절되면 이 작품은 거기서 멈춘다
    (보유 수는 작품마다 따로라서 뒤 회차도 같은 이유로 못 연다)."""
    used: list[int] = []
    remaining: int | None = None
    skipped_waiting = 0  # 첫 대여권 회차에 닿기 전에 건너뛴 회차 수(로그 한 줄로 알려 준다)
    attempted = False
    for episode in locked:
        if len(downloaded) >= max_episodes:
            break
        if should_continue is not None and not should_continue():
            break
        if not rental_eligible(episode, series_item):
            if not attempted:
                skipped_waiting += 1
            continue
        if not attempted and skipped_waiting and on_progress:
            on_progress(f"기다무로 열 수 있거나 N일 후 무료인 잠긴 회차 {skipped_waiting}개는 건너뛰고(기다리면 열립니다) 대여권이 필요한 회차부터 봅니다")
        attempted = True
        ok, reason, left = await client.use_rental_ticket(episode.product_id)
        if left is not None:
            remaining = left
        if not ok:
            if on_progress:
                on_progress(f"{episode.number}번 회차: {reason} — 이 작품의 대여권 사용은 여기서 멈춥니다")
            break
        used.append(episode.number)
        if on_progress:
            on_progress(f"{episode.number}번 회차를 대여권으로 열었습니다 (남은 대여권 {left}장)")
        path = await download_episode(client, series_id, episode, folder)
        if path is None:
            if on_progress:
                on_progress(f"{episode.number}번 회차 받기 실패 — 대여권으로 이미 열렸으니 대여 기간 안에 다음 실행에서 다시 받습니다" + _failure_note(client))
            return used, remaining, episode.number
        downloaded.append(episode.number)
        items.append((episode.number, episode.subtitle))
        if on_published is not None:
            on_published(episode, path)
        if on_progress:
            on_progress(f"{episode.number}번 회차 받음 ({path.name})")
    return used, remaining, None


class _LockedEpisodeOpener:
    """수동 다운로드에서 고른 잠긴 회차를 기다무/대여권으로 여는 규칙. 이용권 정보는 처음 필요할 때 한 번만 조회하고, 기다무는 한 장이라
    고른 잠긴 회차 중 번호가 가장 앞선 하나만 연다. 결과(기다무/대여권 사용, 건너뜀)와 진행 문구는 여기서 남긴다."""

    def __init__(self, client: KakaoPageClient, series_id: int, series_item: dict, result: SelectedResult, use_rental_tickets: bool, on_progress=None) -> None:
        self.client, self.series_id, self.series_item = client, series_id, series_item
        self.result, self.use_rental_tickets, self.on_progress = result, use_rental_tickets, on_progress
        self.ticket = None  # 잠긴 회차를 고른 경우에만 조회한다
        self.waitfree_spent = False

    def _say(self, message: str) -> None:
        if self.on_progress:
            self.on_progress(message)

    async def open(self, row, number: int) -> bool:
        """잠긴 회차를 열 수 있으면 열고 True(받으러 간다), 못 열면 이유와 함께 건너뛴 것으로 기록하고 False."""
        access = await self._try_waitfree(row)
        opened, reason = access.state == "opened", access.reason
        if access.state == "checking":
            self.result.waitfree_pending.append(number)
            self.result.skipped_locked.append(number)
            self._say(f"{number}번 회차: {reason} — 건너뜀")
            return False
        rental_opened = False
        if not opened and self.use_rental_tickets and rental_eligible(row.episode, self.series_item):
            # 확인을 받은 경우에만: 기다무로 못 여는 회차를 대여권으로 연다(보유 수를 넘으면 나머지는 건너뜀)
            if self.result.rental_remaining == 0:
                reason = "대여권이 부족합니다"
            else:
                rental_opened, reason, left = await self.client.use_rental_ticket(row.episode.product_id)
                if left is not None:
                    self.result.rental_remaining = left
                opened = rental_opened
        if not opened:
            self.result.skipped_locked.append(number)
            self._say(f"{number}번 회차: {reason} — 건너뜀")
            return False
        if rental_opened:
            self.result.rental_used.append(number)
            self._say(f"{number}번 회차를 대여권으로 열었습니다 (남은 대여권 {self.result.rental_remaining}장)")
        elif access.used_now:
            self.result.ticket_used.append(number)
            self._say(f"{number}번 회차를 기다무로 열었습니다")
        return True

    async def _try_waitfree(self, row) -> WaitFreeAccess:
        """기다무로 열어 본다 → (열었는가, 못 열었을 때의 이유). 이미 못 연다고 아는 경우(한 장을 썼거나, 기다무가 없거나, 기다무 불가 회차)는 이용권 조회도 하지 않는다."""
        product_id = row.episode.product_id
        if waitfree_receipts.get(self.series_id, product_id) is not None:
            if row.episode.hidden:
                return WaitFreeAccess("checking", "아직 공개되지 않아 기다무 사용 결과 확인 대기")
            return await self.client.check_waitfree_receipt(self.series_id, product_id)
        if self.waitfree_spent:
            return WaitFreeAccess("unavailable", "기다무는 한 장이라 하나만 열 수 있습니다")
        if not waitfree_supported(self.series_item):
            return WaitFreeAccess("unavailable", "이 작품은 기다무가 없습니다")
        if row.episode.waitfree_blocked or row.episode.hidden:
            return WaitFreeAccess("unavailable", "기다무로 열 수 없는 회차입니다")
        self.ticket = self.ticket or await self.client.ticket_info(self.series_id)
        if self.ticket is None and hasattr(self.client, 'raise_if_unavailable'):
            self.client.raise_if_unavailable()
        self.ticket = self.ticket or TicketInfo()
        if not self.ticket.waitfree_ready:
            return WaitFreeAccess("unavailable", "잠김(대여권 필요)")
        access = await self.client.use_waitfree_ticket(self.series_id, product_id)
        self.waitfree_spent = True
        if access.used_now:
            waitfree_sync.remember(self.series_id, self.client.last_waitfree_charged_at)
        return access


async def _download_selected_episode(client: KakaoPageClient, series_id: int, row, number: int, folder: Path, result: SelectedResult, on_progress=None) -> None:
    """고른 회차 하나를 받아 결과에 남긴다. 다시 받다가 실패하면 원래 파일은 그대로 남는다."""
    identity = (series_id, row.episode.product_id)
    replaced = any((file.series_id, file.product_id) == identity for file in scan_existing_files(folder))
    path = await download_episode(client, series_id, row.episode, folder)
    if path is None:
        result.failed.append(number)
        if on_progress:
            on_progress(f"❌ {number}번 회차 받기 실패" + (" (기존 파일은 그대로 둡니다)" if row.downloaded and not row.archived else ""))
        return
    result.downloaded.append(number)
    result.downloaded_items.append((number, row.episode.subtitle))
    if waitfree_receipts.get(*identity) is not None:
        waitfree_receipts.complete(*identity)
    if replaced:
        result.replaced.append(number)
    if on_progress:
        on_progress(f"✅ {number}번 회차 {'다시 받아 교체' if replaced else '완료'} ({path.name})")


async def download_selected(
    client: KakaoPageClient, *, series_id: int, title: str | None, numbers: list[int], download_root: str, on_progress=None,
    use_rental_tickets: bool = False,
) -> SelectedResult:
    """수동 다운로드 — 분석 표에서 고른 회차들을 번호순으로 받는다. 같은 상품으로 확인된 회차는 다시 받아 교체한다.
    (자동 다운로드와 달리 수동은 "다시 받기"가 목적일 수 있다). 잠긴 회차는 기다무/대여권으로 열 수 있을 때만 열고(_LockedEpisodeOpener) 못 열면 건너뛰고,
    하나가 실패해도 나머지는 계속한다(직접 고른 것이라 순서를 끊을 이유가 없다). 다시 받다가 실패하면 원래 파일은 그대로 남는다."""
    result = SelectedResult()
    listing = await client.list_episodes(series_id)
    if listing is None:
        result.not_found = sorted(set(numbers))
        return result
    series_item, episodes = listing
    if is_excluded_title(series_item.get("title")):  # 제목에 "단행본"이 있는 작품은 받지 않는다(kakao_filters)
        result.not_found = sorted(set(numbers))
        return result
    result.title = title or series_item.get("title") or str(series_id)
    folder = series_folder(download_root, result.title)
    plan = kakao_records.plan_for_catalog(series_id, episodes, scan_existing_files(folder), series_item.get("title") or "")
    rows = {row.episode.number: row for row in plan.rows}
    opener = _LockedEpisodeOpener(client, series_id, series_item, result, use_rental_tickets, on_progress)
    for number in sorted(set(numbers)):
        row = rows.get(number)
        if row is None:
            result.not_found.append(number)
            continue
        if not row.episode.accessible and not await opener.open(row, number):
            continue
        await _download_selected_episode(client, series_id, row, number, folder, result, on_progress)
    if result.downloaded:
        await write_series_metadata(series_item, series_id, folder, on_progress, await client.fetch_about(series_id))
    return result


def write_info_xml(series_item: dict, series_id: int, folder: Path, about: dict | None = None) -> None:
    """작품 폴더의 info.xml을 최신 정보로 (다시) 쓰고, 파일명 템플릿 {author}용 글 작가도 저장한다. 받을 때마다/메타 동기화 때마다 같은 규칙."""
    writers, _, originals = split_authors(about)
    repository.set_kakao_authors(series_id, writers, originals)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "info.xml").write_text(comicinfo.build_kakao_comicinfo_xml(series_item, series_id, about), encoding="utf-8")


async def build_series_metadata_bundle(client: "KakaoPageClient", series_id: int) -> MetadataBundle | None:
    """분석한 카카오페이지 웹툰의 info.xml과 공식 표지(cover.jpg)를 서버 폴더나 DB에 쓰지 않고 메모리로 만든다(브라우저 다운로드용 "표지·정보 받기").
    작품 정보를 못 받으면 None, 표지만 못 받으면 info.xml만 담고 warnings에 표시를 남긴다. write_info_xml과 달리 작가 정보 저장 같은 DB 쓰기는 하지 않는다."""
    series_item = await client.fetch_series_item(series_id)
    if series_item is None:
        return None
    about = await client.fetch_about(series_id)
    files = {"info.xml": comicinfo.build_kakao_comicinfo_xml(series_item, series_id, about).encode("utf-8")}
    warnings: list[str] = []
    cover = await asyncio.to_thread(kakao_cover.fetch_official_cover_bytes, str(series_id))
    if cover:
        files["cover.jpg"] = cover
    else:
        warnings.append(COVER_MISSING)
    return MetadataBundle(title=series_item.get("title") or str(series_id), files=files, warnings=warnings)


async def write_series_metadata(series_item: dict, series_id: int, folder: Path, on_progress=None, about: dict | None = None) -> None:
    """받은 뒤 작품 폴더에 info.xml을 쓰고(네이버와 같이 받을 때마다 최신 정보로 덮어씀), 표지(cover)가 없으면
    카카오페이지 공식 표지를 받아 저장한다. 실패해도 다운로드 결과에는 영향을 주지 않는다."""
    try:
        write_info_xml(series_item, series_id, folder, about)
        if not any(folder.glob("cover.*")):
            cover = await asyncio.to_thread(kakao_cover.fetch_official_cover_bytes, str(series_id))
            if cover:
                (folder / "cover.jpg").write_bytes(cover)
            elif on_progress:
                on_progress("표지 이미지를 받지 못했습니다(다음에 다시 시도)")
    except Exception as e:
        log.warning("카카오페이지 info.xml/표지 저장 실패 (%s): %s", folder, e)
