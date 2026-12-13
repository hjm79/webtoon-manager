"""
comic.naver.com 내부 API 호출 전담 모듈.

원칙: raw dict 파싱은 이 파일에서만 한다. 다른 모듈(downloader/tracker/comicinfo)은
여기서 반환하는 TitleInfo/EpisodeInfo 같은 정리된 객체만 사용한다 (SRP).
"""

import asyncio
import logging
import re
from typing import Optional

import aiohttp

from app import weekdays
from app.constants import (
    DEFAULT_HEADERS,
    EPISODE_LIST_MAX_RETRIES,
    NAVER_ARTIST_OTHER_TITLES_URL,
    NAVER_CURATION_LIST_URL,
    NAVER_CURATION_META_URL,
    NAVER_INFO_URL,
    NAVER_MOBILE_LIST_URL,
    NAVER_LIST_URL,
    NAVER_SEARCH_ALL_URL,
    NAVER_TAG_SHORTCUT_URL,
    NAVER_WEEKDAY_LIST_URL,
    RETRY_BACKOFF_BASE_SECONDS,
)
from app.models import EpisodeInfo, NaverListItem, SearchResultItem, TitleInfo, TitlePage

log = logging.getLogger(__name__)

_WEBTOON_CODE_TO_TYPE = {
    "WEBTOON": "webtoon",
    "CHALLENGE": "challenge",
    "BEST_CHALLENGE": "bestChallenge",
}

# 네이버 API의 genreTypes는 "FANTASY" 같은 내부 코드값이다. 이 표는 네이버 자체의
# "webtoon/tagList/genre" API 응답(실제 HAR로 캡처해서 확인한 공식 코드-한국어
# 대응표, 2026-09 기준)을 그대로 옮긴 것 — 추측한 값이 아니다. 여기 없는 코드가
# 나오면(네이버가 새 장르를 추가하는 등) 원래 코드값을 그대로 남긴다.
_GENRE_CODE_TO_KOREAN = {
    "PURE": "로맨스",
    "FANTASY": "판타지",
    "ACTION": "액션",
    "DAILY": "일상",
    "THRILL": "스릴러",
    "COMIC": "개그",
    "HISTORICAL": "무협/사극",
    "DRAMA": "드라마",
    "SENSIBILITY": "감성",
    "SPORTS": "스포츠",
}


class NaverApiError(Exception):
    """네이버 API 요청이 최종적으로 실패했을 때."""


def _parse_title_info(raw: dict, title_id: str) -> TitleInfo:
    age = raw.get("age") or {}
    gfp = raw.get("gfpAdCustomParam") or {}

    # 실제 응답에는 "author" 필드가 없다(항상 null) — 작가 정보는 전부
    # communityArtists 하나에 artistId/name/artistTypeList로 들어있다.
    # (예전 코드는 존재하지도 않는 author.writers를 읽고 있어서 이름이 단 한 번도
    # 채워진 적이 없었다 — 실제 API 응답을 다시 캡처해서 확인한 뒤 고쳤다.)
    writer_id_name_pairs: list[tuple[str, str]] = []
    painter_names: list[str] = []
    novel_origin_names: list[str] = []
    origin_id_name_pairs: list[tuple[str, str]] = []
    writer_ids: set[str] = set()

    for artist in raw.get("communityArtists") or []:
        artist_id = artist.get("artistId")
        artist_name = artist.get("name", "")
        artist_types = artist.get("artistTypeList") or []
        if artist_id is None:
            continue
        if "ARTIST_WRITER" in artist_types:
            writer_ids.add(str(artist_id))
            writer_id_name_pairs.append((str(artist_id), artist_name))
        if "ARTIST_PAINTER" in artist_types and artist_name:
            painter_names.append(artist_name)
        if "ARTIST_NOVEL_ORIGIN" in artist_types and artist_name:
            # 소설 등 원작자 — ComicInfo 표준엔 전용 태그가 없어서 Notes에 별도로 적어준다.
            novel_origin_names.append(artist_name)
            origin_id_name_pairs.append((str(artist_id), artist_name))

    genre_codes = list(gfp.get("genreTypes") or [])
    genres_ko = [_GENRE_CODE_TO_KOREAN.get(code, code) for code in genre_codes]

    return TitleInfo(
        title_id=title_id,
        title_name=raw.get("titleName", ""),
        synopsis=raw.get("synopsis", ""),
        is_adult=(age.get("type") == "RATE_18"),
        webtoon_type=_WEBTOON_CODE_TO_TYPE.get(raw.get("webtoonLevelCode", ""), "webtoon"),
        is_finished=bool(raw.get("finished")),
        thumbnail_url=raw.get("thumbnailUrl", ""),
        writer_names=[name for _id, name in writer_id_name_pairs if name],
        painter_names=painter_names,
        novel_origin_names=novel_origin_names,
        origin_id_name_pairs=origin_id_name_pairs,
        writer_ids=writer_ids,
        writer_id_name_pairs=writer_id_name_pairs,
        genres=genre_codes,
        genres_ko=genres_ko,
        tags=list(gfp.get("tags") or []),
        age_description=age.get("description", ""),
        is_paused=bool(raw.get("rest", False)),
        is_new=bool(raw.get("new", False)),
        weekdays=weekdays.from_naver(raw.get("publishDayOfWeekList")),
    )


async def fetch_title_info(
    session: aiohttp.ClientSession, title_id: str, timeout_seconds: int
) -> Optional[TitleInfo]:
    try:
        async with session.get(
            NAVER_INFO_URL,
            params={"titleId": title_id},
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status != 200:
                log.error("title info 요청 실패 (titleId=%s): HTTP %s", title_id, response.status)
                return None
            raw = await response.json()
            return _parse_title_info(raw, title_id)
    except Exception as e:
        log.error("title info 요청 중 예외 (titleId=%s): %s", title_id, e)
        return None


_MOBILE_HEADERS = {**DEFAULT_HEADERS, "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"}


async def fetch_title_page(session: aiohttp.ClientSession, title_id: str, timeout_seconds: int) -> TitlePage:
    """작품 페이지(모바일)에서 HTTP 상태, 연재 요일, 완결 표시를 읽는다 — 요일별 목록에서 빠진 작품(장기 휴재 등)의 요일을 알아내는 유일한 경로.
    HTTP 오류는 상태만 남기고(진단용), 요청 자체가 실패하면(예외) 상태도 None."""
    try:
        async with session.get(
            NAVER_MOBILE_LIST_URL,
            params={"titleId": title_id},
            headers=_MOBILE_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status != 200:
                log.warning("작품 페이지 요청 실패 (titleId=%s): HTTP %s", title_id, response.status)
                return TitlePage(status=response.status)
            html = await response.text()
            return TitlePage(status=200, days=weekdays.parse_title_page(html), finished=weekdays.parse_title_finished(html))
    except Exception as e:
        log.warning("작품 페이지 요청 중 예외 (titleId=%s): %s", title_id, e)
        return TitlePage(status=None)


async def fetch_title_weekdays(session: aiohttp.ClientSession, title_id: str, timeout_seconds: int) -> TitlePage:
    """작품의 연재 요일/완결 표시를 알아낸다 — 작품 정보 API(publishDayOfWeekList)가 먼저다. 휴재 중인 성인(18세) 작품은 요일별 목록에서도 빠지고 로그인 없이 읽는
    모바일 작품 페이지에도 요일 칸이 없어서 "기타"에 남았는데, 정보 API는 요일을 준다(실제 응답으로 확인). 정보 API가 실패했거나(HTTP 오류/예외/JSON 아님)
    요일이 비어 있는데 완결도 아니면 모바일 작품 페이지(fetch_title_page)로 한 번 더 확인한다. 둘 다 요일을 못 얻으면 정보 API의 상태를 남긴다(진단용)."""
    info_status, days, finished, paused = None, [], None, None
    try:
        async with session.get(
            NAVER_INFO_URL, params={"titleId": title_id}, headers=DEFAULT_HEADERS, timeout=aiohttp.ClientTimeout(total=timeout_seconds)
        ) as response:
            info_status = response.status
            if response.status == 200:
                raw = await response.json()
                days = weekdays.from_naver(raw.get("publishDayOfWeekList"))
                finished = bool(raw.get("finished"))
                paused = bool(raw.get("rest"))
    except Exception as e:
        log.warning("작품 정보(요일) 요청 실패 (titleId=%s): %s", title_id, e)
        info_status, days, finished, paused = None, [], None, None
    if days or finished:
        return TitlePage(status=200, days=days, finished=finished, paused=paused)
    page = await fetch_title_page(session, title_id, timeout_seconds)  # 정보 API가 실패했거나 요일이 비어 있다
    if page.status == 200 and page.days:
        return TitlePage(status=200, days=page.days, finished=finished if finished is not None else page.finished, paused=paused)
    if page.status == 200 and info_status != 200:
        return TitlePage(status=200, days=[], finished=page.finished)  # 정보 API는 실패했고 페이지는 읽었지만 요일이 없다
    if info_status == 200:
        return TitlePage(status=200, days=[], finished=finished, paused=paused)  # 정보 API도 페이지도 요일이 없다(완결 아님) — "요일 없음"
    return TitlePage(status=info_status if info_status is not None else page.status, days=[], finished=None)


async def fetch_title_page_weekdays(session: aiohttp.ClientSession, title_id: str, timeout_seconds: int) -> Optional[list[str]]:
    """fetch_title_page에서 요일만 — 읽었으면 mon~sun 목록, 페이지에 요일이 없으면 [], 요청이 실패했으면 None(못 알아낸 것과 "요일 없음"을 구분)."""
    page = await fetch_title_page(session, title_id, timeout_seconds)
    return page.days if page.status == 200 else None


async def _fetch_episode_list_page(
    session: aiohttp.ClientSession,
    title_id: str,
    page: int,
    cookies: dict[str, str],
    timeout_seconds: int,
) -> Optional[dict]:
    last_error: Optional[Exception] = None
    for attempt in range(EPISODE_LIST_MAX_RETRIES + 1):
        try:
            async with session.get(
                NAVER_LIST_URL,
                params={"titleId": title_id, "page": page},
                headers=DEFAULT_HEADERS,
                cookies=cookies,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            ) as response:
                if response.status == 200:
                    return await response.json()
                last_error = NaverApiError(f"HTTP {response.status}")
        except Exception as e:
            last_error = e

        if attempt < EPISODE_LIST_MAX_RETRIES:
            await asyncio.sleep(RETRY_BACKOFF_BASE_SECONDS * (2**attempt))

    log.error(
        "episode list 페이지 요청 최종 실패 (titleId=%s, page=%s): %s", title_id, page, last_error
    )
    return None


async def check_adult_access(
    session: aiohttp.ClientSession, title_id: str, cookies: dict[str, str], timeout_seconds: int
) -> Optional[bool]:
    """성인 작품 회차 목록 1페이지를 한 번만 요청한다. 200이면 True, 401/403이면 False, 그 밖(연결 실패 등)은 None."""
    try:
        async with session.get(NAVER_LIST_URL, params={"titleId": title_id, "page": 1}, headers=DEFAULT_HEADERS,
                               cookies=cookies, timeout=aiohttp.ClientTimeout(total=timeout_seconds)) as response:
            if response.status == 200:
                return True
            return False if response.status in (401, 403) else None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def fetch_all_episodes(
    session: aiohttp.ClientSession,
    title_id: str,
    cookies: dict[str, str],
    timeout_seconds: int,
) -> list[EpisodeInfo]:
    """
    전체 회차를 no 오름차순으로 반환한다. 페이지 조회에 실패하거나 불완전한 목록이면 NaverApiError를 낸다.
    """
    first_page = await _fetch_episode_list_page(session, title_id, 1, cookies, timeout_seconds)
    if not isinstance(first_page, dict) or not isinstance(first_page.get("articleList"), list):
        raise NaverApiError(f"회차 목록 1페이지를 받지 못했습니다 (titleId={title_id})")

    pagination = first_page.get("pageInfo") or {}
    total_pages = pagination.get("totalPages", 1) if isinstance(pagination, dict) else None
    if type(total_pages) is not int or total_pages < 0:
        raise NaverApiError(f"잘못된 회차 목록 페이지 수 (titleId={title_id})")

    pages_raw = [first_page]
    if total_pages > 1:
        tasks = [
            _fetch_episode_list_page(session, title_id, page, cookies, timeout_seconds)
            for page in range(2, total_pages + 1)
        ]
        later_pages = await asyncio.gather(*tasks)
        failed_pages = [page for page, data in zip(range(2, total_pages + 1), later_pages)
                        if not isinstance(data, dict) or not data.get("articleList")]
        if failed_pages:
            # 한 페이지라도 빠진 목록을 그대로 쓰면 빠진 회차를 모른 채 더 큰 번호를 받아서, 그 사이 회차가 영영 누락된다 — 불완전한 목록은 오류로 올린다.
            raise NaverApiError(f"회차 목록 {', '.join(str(p) for p in failed_pages)}페이지를 받지 못했습니다 (titleId={title_id}, 전체 {total_pages}페이지)")
        pages_raw.extend(later_pages)

    episodes: list[EpisodeInfo] = []
    seen_numbers: set[int] = set()
    for page, page_data in enumerate(pages_raw, 1):
        articles = page_data.get("articleList")
        if not isinstance(articles, list) or (not articles and total_pages > 1):
            raise NaverApiError(f"불완전한 회차 목록 {page}페이지 (titleId={title_id})")
        for article in articles:
            number = article.get("no") if isinstance(article, dict) else None
            if type(number) is not int or number <= 0 or number in seen_numbers:
                raise NaverApiError(f"잘못되거나 중복된 회차가 있는 {page}페이지 (titleId={title_id})")
            seen_numbers.add(number)
            episodes.append(
                EpisodeInfo(
                    episode_no=number,
                    subtitle=article.get("subtitle", ""),
                    is_locked=bool(article.get("thumbnailLock")),
                )
            )

    episodes.sort(key=lambda ep: ep.episode_no)
    return episodes


async def fetch_latest_episode(
    session: aiohttp.ClientSession, title_id: str, timeout_seconds: int, cookies: Optional[dict[str, str]] = None
) -> Optional[EpisodeInfo]:
    """이 작품의 가장 최근(가장 큰 번호) 회차만 가볍게 확인한다 — 목록 1페이지에는
    최신 회차부터 나오므로, 전체 회차를 안 받아도 바로가기 URL을 만들거나 새 회차를 알아챌 수 있다.
    성인 작품은 성인 인증 쿠키가 없으면 회차 목록이 비어서 오므로 cookies를 넘겨야 한다."""
    page_data = await _fetch_episode_list_page(session, title_id, 1, cookies or {}, timeout_seconds)
    if not page_data:
        return None
    articles = page_data.get("articleList") or []
    if not articles:
        return None
    latest = max(articles, key=lambda a: a.get("no", 0))
    return EpisodeInfo(episode_no=latest.get("no", 0), subtitle=latest.get("subtitle", ""), is_locked=bool(latest.get("thumbnailLock")))


async def fetch_latest_episode_no(
    session: aiohttp.ClientSession, title_id: str, timeout_seconds: int, cookies: Optional[dict[str, str]] = None
) -> Optional[int]:
    """가장 최근 회차의 번호만(없으면 None)."""
    latest = await fetch_latest_episode(session, title_id, timeout_seconds, cookies)
    return latest.episode_no if latest else None


def free_episodes_only(episodes: list[EpisodeInfo]) -> list[EpisodeInfo]:
    """썸네일 잠금(유료/미공개)이 걸린 첫 회차를 만나면 그 이후는 제외한다."""
    free: list[EpisodeInfo] = []
    for episode in episodes:
        if episode.is_locked:
            break
        free.append(episode)
    return free


async def fetch_full_webtoon_list(
    session: aiohttp.ClientSession, timeout_seconds: int
) -> list[NaverListItem]:
    """
    네이버 '요일전체' 탭과 동일한 API를 한 번 호출해서 전체 목록을 가져온다.

    실제 응답 형태(HAR 캡처로 확인): GET /api/webtoon/titlelist/weekday?order=user
    -> {"titleListMap": {"MONDAY": [...], "TUESDAY": [...], ...}}
    각 항목의 up=새 에피소드 업데이트(UP 아이콘), rest=휴재, finish=완결, adult=성인.
    """
    try:
        async with session.get(
            NAVER_WEEKDAY_LIST_URL,
            params={"order": "user"},
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status != 200:
                raise NaverApiError(f"요일별 전체 목록 조회 실패: HTTP {response.status}")
            data = await response.json()
    except NaverApiError:
        raise
    except Exception as e:
        raise NaverApiError(f"요일별 전체 목록 조회 예외: {e}") from e

    title_list_map = data.get("titleListMap") or {}
    merged: dict[str, NaverListItem] = {}

    for weekday, items in title_list_map.items():
        for item in items:
            raw_id = item.get("titleId")
            if raw_id is None or str(raw_id) == "":
                continue  # id가 없거나 null이면 건너뛴다(str(None)이 "None"이라는 가짜 번호가 되지 않게)
            title_id = str(raw_id)

            existing = merged.get(title_id)
            if existing:
                if weekday not in existing.weekdays:
                    existing.weekdays.append(weekday)
                continue

            merged[title_id] = NaverListItem(
                title_id=title_id,
                title_name=item.get("titleName", ""),
                thumbnail_url=item.get("thumbnailUrl", ""),
                weekdays=[weekday],
                is_finished=bool(item.get("finish")),
                is_paused=bool(item.get("rest")),
                has_update=bool(item.get("up")),
                is_new=bool(item.get("new")),
                is_adult=bool(item.get("adult")),
                author_summary=item.get("author", ""),
            )

    return sorted(merged.values(), key=lambda x: x.title_name)


async def fetch_tag_catalog(
    session: aiohttp.ClientSession, timeout_seconds: int
) -> list[dict]:
    """네이버가 제공하는 전체 태그(큐레이션) 카탈로그. [{"tag_id": "134", "tag_name": "먼치킨"}, ...]"""
    try:
        async with session.get(
            NAVER_TAG_SHORTCUT_URL,
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status != 200:
                raise NaverApiError(f"태그 카탈로그 조회 실패: HTTP {response.status}")
            data = await response.json()
    except NaverApiError:
        raise
    except Exception as e:
        raise NaverApiError(f"태그 카탈로그 조회 예외: {e}") from e

    return [
        {"tag_id": str(item["id"]), "tag_name": item.get("text", item.get("name", ""))}
        for item in data.get("tagItemList") or []
        if item.get("type") == "CUSTOM_TAG" and item.get("id") is not None
    ]


async def search_webtoons(
    session: aiohttp.ClientSession, keyword: str, timeout_seconds: int, *, raise_on_error: bool = False
) -> list[SearchResultItem]:
    """
    네이버 통합검색. 제목뿐 아니라 작가 이름으로도 매칭되고, 요일별 목록 API와 달리
    장기 휴재작도 검색 결과에 나온다 (weekday API의 한계를 우회할 수 있는 유일한 경로).

    응답에 여러 카테고리(searchWebtoonResult, searchNbooksComicResult 등)가 섞여 있는데,
    실제 titleId를 담고 있는 카테고리만(예: searchNbooksComicResult는 titleId가 아니라
    별개의 contentId라 여기서 걸러진다) 골라서 파싱한다.
    """
    try:
        async with session.get(
            NAVER_SEARCH_ALL_URL,
            params={"keyword": keyword},
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            status = response.status
            data = await response.json() if status == 200 else None
    except Exception as e:
        log.error("통합검색 예외 (keyword=%s): %s", keyword, e)
        if raise_on_error:
            raise NaverApiError("네이버 검색 응답을 받지 못했습니다") from e
        return []

    if status != 200:
        log.error("통합검색 실패 (keyword=%s): HTTP %s", keyword, status)
        if raise_on_error:
            raise NaverApiError(f"네이버 검색 실패: HTTP {status}")
        return []
    if not isinstance(data, dict):
        if raise_on_error:
            raise NaverApiError("네이버 검색 응답 형식이 올바르지 않습니다")
        return []
    results: list[SearchResultItem] = []
    seen_ids: set[str] = set()

    # 응답엔 searchBestChallengeResult/searchChallengeResult 등도 titleId를 갖고 있어서
    # 전체를 다 돌면 베스트도전/도전만화가 섞여 들어온다(실제로 확인된 문제) —
    # 정식 연재 웹툰만 원하므로 searchWebtoonResult 하나만 쓴다.
    category = data.get("searchWebtoonResult")
    if raise_on_error and category not in (None, []) and not isinstance(category, dict):
        raise NaverApiError("네이버 웹툰 검색 결과 형식이 올바르지 않습니다")
    if isinstance(category, dict):
        items = category.get("searchViewList")
        if raise_on_error and items is not None and not isinstance(items, list):
            raise NaverApiError("네이버 작품 목록 형식이 올바르지 않습니다")
        for item in items or []:
            title_id = item.get("titleId")
            if title_id is None:  # contentId만 있는(titleId 없는) 카테고리는 건너뜀
                continue
            title_id = str(title_id)
            if title_id in seen_ids:
                continue
            seen_ids.add(title_id)

            authors = [
                (str(a["artistId"]), a.get("name", ""))
                for a in item.get("communityArtists") or []
                if a.get("artistId") is not None
            ]
            genres = [g.get("description", "") for g in item.get("genreList") or [] if g.get("description")]
            tags = [t.get("tagName", "") for t in item.get("tagList") or [] if t.get("tagName")]

            results.append(
                SearchResultItem(
                    title_id=title_id,
                    title_name=item.get("titleName", ""),
                    thumbnail_url=item.get("thumbnailUrl", ""),
                    is_finished=bool(item.get("finished")),
                    is_paused=bool(item.get("rest")),
                    is_adult=bool(item.get("adult")),
                    has_update=bool(item.get("up")),
                    author_ids_names=authors,
                    genres=genres,
                    tags=tags,
                )
            )

    return results



def extract_candidate_author_names(items: list[NaverListItem]) -> list[str]:
    """
    작가 이름 '전체 목록'을 즉시 보여주기 위해, 이미 불러온 요일별 전체목록의 저자
    텍스트("박만사, 남자의 이야기 / 정종택" 같은 조합)를 흩어서 이름 후보를 뽑아낸다.
    추가 API 호출이 전혀 없다 — 748개를 하나씩 조회하는 건 너무 느리고(수 분) 실패도
    잦아서, 대신 이미 공짜로 갖고 있는 이 텍스트에서 후보를 뽑는 방식으로 바꿨다.

    정확한 author_id는 아니라 "둘러보기용 후보" 성격이고(드물게 부제목 같은 잡음이
    섞일 수 있음), 실제 등록은 이 이름으로 검색(search_authors_by_name)해서 얻은
    진짜 id로 한다 — 그 검색은 후보를 실제로 등록할 때만, 1건씩만 호출된다.
    """
    names: set[str] = set()
    for item in items:
        for part in re.split(r"[/,·]", item.author_summary):
            name = part.strip()
            if name:
                names.add(name)
    return sorted(names)



async def fetch_other_titles_by_artist(
    session: aiohttp.ClientSession, title_id: str, timeout_seconds: int
) -> list[dict]:
    try:
        async with session.get(
            NAVER_ARTIST_OTHER_TITLES_URL,
            params={"titleId": title_id},
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status != 200:
                raise NaverApiError(f"작가의 다른 작품 조회 실패: HTTP {response.status}")
            data = await response.json()
            if not isinstance(data, list) or any(not isinstance(item, dict) or item.get("titleId") is None for item in data):
                raise NaverApiError("작가의 다른 작품 응답 형식 오류")
            return data
    except Exception as e:
        log.error("작가의 다른 작품 조회 실패 (titleId=%s): %s", title_id, e)
        raise NaverApiError("작가의 다른 작품 목록을 완전히 조회하지 못했습니다") from e


async def fetch_curation_title_name(
    session: aiohttp.ClientSession, tag_id: int, timeout_seconds: int
) -> str:
    try:
        async with session.get(
            NAVER_CURATION_META_URL,
            params={"type": "CUSTOM_TAG", "id": tag_id},
            headers=DEFAULT_HEADERS,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as response:
            if response.status == 200:
                data = await response.json()
                return data.get("curationTitle", str(tag_id))
    except Exception as e:
        log.error("curation/meta 조회 실패 (tag_id=%s): %s", tag_id, e)
    return str(tag_id)


async def fetch_curation_titles(
    session: aiohttp.ClientSession, tag_id: int, timeout_seconds: int, delay_seconds: float
) -> list[dict]:
    all_items: list[dict] = []
    page = 1
    while True:
        try:
            async with session.get(
                NAVER_CURATION_LIST_URL,
                params={"type": "CUSTOM_TAG", "id": tag_id, "page": page, "pageSize": 100, "order": "USER"},
                headers=DEFAULT_HEADERS,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            ) as response:
                if response.status != 200:
                    raise NaverApiError(f"태그 목록 {page}페이지 조회 실패: HTTP {response.status}")
                data = await response.json()
                if not isinstance(data, dict) or not isinstance(data.get("curationViewList"), list):
                    raise NaverApiError(f"태그 목록 {page}페이지 응답 형식 오류")
                items = data["curationViewList"]
                if any(not isinstance(item, dict) or item.get("titleId") is None for item in items):
                    raise NaverApiError(f"태그 목록 {page}페이지 작품 정보 오류")
                page_info = data.get("pageInfo") or {}
                total_pages = page_info.get("totalPages", page)
                if type(total_pages) is not int or (total_pages < page and not (page == 1 and total_pages == 0 and not items)):
                    raise NaverApiError(f"태그 목록 {page}페이지 페이지 정보 오류")
        except Exception as e:
            log.error("curation/list 예외 (tag_id=%s, page=%s): %s", tag_id, page, e)
            raise NaverApiError(f"태그 목록 {page}페이지를 완전히 조회하지 못했습니다") from e

        all_items.extend(items)
        if page >= total_pages:
            break
        page += 1
        await asyncio.sleep(delay_seconds)

    return all_items
