"""
잡(discovery/download/manual/registry) 진행 상황을 메모리에 잠깐 보관한다 — 실시간
폴링(설정 페이지가 2초마다 조회)용이라 컨테이너 재시작하면 사라져도 무방하다.

실행이 끝나면(finish) 그 실행의 결과(성공/실패 + 로그 전체)를 repository의
job_history 테이블에도 남긴다 — 스케줄대로 자동 실행된 잡이 실제로 돌았는지,
성공했는지를 나중에(설정 페이지를 안 보고 있었어도) 확인할 수 있어야 하기 때문이다.
"""

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

log = logging.getLogger(__name__)

_MAX_LOG_LINES = 300
_lock = threading.Lock()


@dataclass
class _JobStatus:
    status: str = "idle"
    started_at: str | None = None
    finished_at: str | None = None
    log: list[str] = field(default_factory=list)
    download_slot: dict | None = None
    title_results: dict[tuple[str, str], dict] = field(default_factory=dict)


_statuses: dict[str, _JobStatus] = {
    "discovery": _JobStatus(),
    "download": _JobStatus(),
    "manual": _JobStatus(),
    "registry": _JobStatus(),
    "metadata_sync": _JobStatus(),
    "report": _JobStatus(),
    "quick_scan": _JobStatus(),
    "archive": _JobStatus(),
    "bulk_move": _JobStatus(),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def start(job_name: str) -> None:
    with _lock:
        st = _statuses[job_name]
        st.status = "running"
        st.started_at = _now()
        st.finished_at = None
        st.log = []
        st.download_slot = None
        st.title_results = {}


def set_download_slot(scheduled_at: int, platform: str) -> None:
    from app.db import fetchone

    row = fetchone("SELECT download_details FROM scheduled_download_slots WHERE platform=? AND scheduled_at=?",
                   (platform, scheduled_at))
    titles = json.loads(row["download_details"]).get("titles", ()) if row else ()
    with _lock:
        status = _statuses["download"]
        status.download_slot = {"scheduled_at": scheduled_at, "platform": platform}
        status.title_results = {(title["platform"], title["title_id"]): title for title in titles}


def _persist_slot_details() -> None:
    """Preserve each published file if the reserved run is interrupted before finish."""
    from app.db import write_transaction

    status = _statuses["download"]
    if status.download_slot is not None:
        with write_transaction() as conn:
            conn.execute(
                """UPDATE scheduled_download_slots SET download_details=?
                   WHERE platform=? AND scheduled_at=? AND state='running'""",
                (json.dumps({"titles": list(status.title_results.values())}), status.download_slot["platform"],
                 status.download_slot["scheduled_at"]),
            )


def _download_title(platform: str, title_id: str | int, title: str) -> dict:
    return _statuses["download"].title_results.setdefault(
        (platform, str(title_id)),
        {"platform": platform, "title_id": str(title_id), "title": title, "outcome": "saved", "episodes": []},
    )


def set_download_result(platform: str, title_id: str | int, title: str, outcome: str) -> None:
    with _lock:
        result = _download_title(platform, title_id, title)
        result["outcome"] = "saved" if outcome == "up_to_date" and result["episodes"] else outcome
        _persist_slot_details()


def record_download_file(platform: str, title_id: str | int, title: str, number: int, source: str,
                         *, series_ref: str, filename: str) -> None:
    with _lock:
        episodes = _download_title(platform, title_id, title)["episodes"]
        if not any((episode["series_ref"], episode["filename"]) == (series_ref, filename) for episode in episodes):
            episodes.append({"number": number, "source": source, "series_ref": series_ref, "filename": filename,
                             "indexed": False})
            _persist_slot_details()


def log_line(job_name: str, line: str) -> None:
    from app.log_redaction import redact

    line = redact(line)
    with _lock:
        st = _statuses[job_name]
        st.log.append(f"{_now()} — {line}")
        if len(st.log) > _MAX_LOG_LINES:
            st.log = st.log[-_MAX_LOG_LINES:]


def record_event(job_name: str, lines: list[str], success: bool = True) -> None:
    """한 번에 끝나는 일(구독 한 건 등)을 실시간 상태(start/finish)를 거치지 않고 바로 실행 이력 한 건으로 남긴다 —
    같은 이름의 다른 실행이 진행 중이어도 그 로그를 건드리지 않는다."""
    from app import repository  # 순환 import 방지용 지연 import

    now = _now()
    try:
        repository.add_job_history(job_name, now, now, "success" if success else "error", [f"{now} — {line}" for line in lines])
    except Exception as e:
        log.warning("실행 이력 저장 실패 (%s): %s", job_name, e)


_finish_listeners: list = []


def add_finish_listener(listener) -> None:
    """작업이 끝날 때마다 listener(job_name)을 부른다(같은 것을 두 번 등록하지 않는다) — 다운로드 리포트가 "다운로드가 끝났다"를 알기 위해 쓴다."""
    if listener not in _finish_listeners:
        _finish_listeners.append(listener)


def finish(job_name: str, success: bool, *,
           outcome: Literal["partial", "cancelled", "blocked_auth", "blocked_storage", "retry_wait", "waitfree_pending"] | None = None) -> None:
    status = outcome or ("success" if success else "error")
    with _lock:
        st = _statuses[job_name]
        st.status = status
        st.finished_at = _now()
        started_at, finished_at, log_copy = st.started_at, st.finished_at, list(st.log)
        details = {
            "slot": st.download_slot,
            "titles": list(st.title_results.values()),
        } if job_name == "download" and (st.download_slot or st.title_results) else None

    # DB 쓰기는 락 밖에서 — repository의 write_transaction이 자체적으로 직렬화하므로
    # job_status의 락을 오래 붙잡을 필요가 없다.
    from app import repository  # 순환 import 방지용 지연 import

    try:
        repository.add_job_history(job_name, started_at or finished_at, finished_at, status, log_copy,
                                   download_details=details)
    except Exception as e:
        log.warning("실행 이력 저장 실패 (%s): %s", job_name, e)  # 이력 저장 실패가 잡 자체의 실행 결과에 영향을 주면 안 되지만, 흔적은 남긴다

    for listener in list(_finish_listeners):
        try:
            listener(job_name)
        except Exception as e:
            log.warning("작업 종료 리스너 실패 (%s): %s", job_name, e)  # 리스너 실패가 작업 결과에 영향을 주면 안 된다


def snapshot() -> dict:
    with _lock:
        return {
            name: {
                "status": st.status,
                "started_at": st.started_at,
                "finished_at": st.finished_at,
                "log": list(st.log),
            }
            for name, st in _statuses.items()
        }
