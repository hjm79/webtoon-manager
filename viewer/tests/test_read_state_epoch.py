import pytest

from app import access_control, db, profile_progress, profile_time_restrictions, profiles
from conftest import make_chapter_zip


def _series(client, library):
    for number in range(3):
        make_chapter_zip(str(library / "naver" / "Reset epoch" / f"{number + 1:03d}.zip"), page_count=2)
    assert client.post("/api/rescan").status_code == 200
    sid = client.get("/api/series").json()[0]["id"]
    return sid


def _chapters(client, sid):
    return client.get(f"/api/series/{sid}/chapters").json()


def _save(client, sid, chapters, epoch, sequence, session="reader-session-open-tab"):
    body = {
        "chapter_id": chapters[1]["id"], "page_index": 1, "page_offset": 0.4, "completed": False,
        "reading_from_chapter_id": chapters[0]["id"], "read_chapter_ids": [chapters[0]["id"]],
        "client_session_id": session, "client_sequence": sequence,
    }
    if epoch is not None:
        body["read_state_epoch"] = epoch
    return client.put(f"/api/series/{sid}/progress", json=body).json()


@pytest.fixture(params=[False, True], ids=["admin", "profile"])
def reader(request, client, library, monkeypatch):
    sid = _series(client, library)
    profile = None
    if request.param:
        profile_progress.init_schema()
        profile_time_restrictions.init_schema()
        profiles.init_schema()
        profile = profiles.create_profile("Epoch reader")
        profiles.set_allowed_series(profile["id"], [sid])
        monkeypatch.setattr(access_control, "get_profile", lambda request: profile)
    return sid, profile


@pytest.mark.parametrize("reset", [
    {"scope": "all", "read": False},
    {"scope": "chapter", "read": False, "chapter_index": 0},
])
def test_tab_opened_before_reset_cannot_revive_its_reading(client, reader, reset):
    sid, profile = reader
    data = _chapters(client, sid)
    chapters, epoch = data["chapters"], data["read_state_epoch"]
    assert _save(client, sid, chapters, epoch, 1)["saved"] is True

    body = {key: value for key, value in reset.items() if key != "chapter_index"}
    if "chapter_index" in reset:
        body["chapter_id"] = chapters[reset["chapter_index"]]["id"]
    assert client.put(f"/api/series/{sid}/read-state", json=body).json()["saved"] is True
    assert access_control.get_progress(profile, sid) is None
    assert not access_control.get_read_chapter_ids(profile, sid)

    # The open tab keeps its old epoch; any later save (scroll, close, pagehide) must not restore the old record.
    stale = _save(client, sid, chapters, epoch, 2)
    assert stale == {"ok": True, "saved": False, "reason": "read_state_changed"}
    assert access_control.get_progress(profile, sid) is None
    assert not access_control.get_read_chapter_ids(profile, sid)
    assert client.get(f"/api/series/{sid}/continue").json() == {"chapter_id": chapters[0]["id"], "page_index": 0}

    # A reader opened after the reset reads normally.
    fresh = _chapters(client, sid)["read_state_epoch"]
    assert fresh != epoch
    assert _save(client, sid, chapters, fresh, 1, session="reader-session-after-reset")["saved"] is True
    assert access_control.get_progress(profile, sid)["chapter_id"] == chapters[1]["id"]


def test_epoch_is_stable_without_manual_read_changes(client, reader):
    sid, profile = reader
    data = _chapters(client, sid)
    epoch = data["read_state_epoch"]
    assert _save(client, sid, data["chapters"], epoch, 1)["saved"] is True
    assert _chapters(client, sid)["read_state_epoch"] == epoch


def test_saves_without_epoch_keep_previous_behavior(client, reader):
    sid, profile = reader
    chapters = _chapters(client, sid)["chapters"]
    client.put(f"/api/series/{sid}/read-state", json={"scope": "all", "read": False})
    assert _save(client, sid, chapters, None, 1)["saved"] is True
    assert access_control.get_progress(profile, sid)["chapter_id"] == chapters[1]["id"]


def test_epochs_are_separate_per_reader(client, library, monkeypatch):
    sid = _series(client, library)
    admin_epoch = _chapters(client, sid)["read_state_epoch"]
    profile_progress.init_schema()
    profile_time_restrictions.init_schema()
    profiles.init_schema()
    profile = profiles.create_profile("Other reader")
    profiles.set_allowed_series(profile["id"], [sid])
    monkeypatch.setattr(access_control, "get_profile", lambda request: profile)
    client.put(f"/api/series/{sid}/read-state", json={"scope": "all", "read": False})
    monkeypatch.setattr(access_control, "get_profile", lambda request: None)
    assert _chapters(client, sid)["read_state_epoch"] == admin_epoch
    assert db.get_read_state_epoch("admin", sid) == admin_epoch
