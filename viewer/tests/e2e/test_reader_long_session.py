import httpx
from playwright.sync_api import expect

from conftest import make_chapter_zip

TOP_VISIBLE = """() => { for (const img of document.querySelectorAll('#pages img')) {
  const rect = img.getBoundingClientRect();
  if (rect.top <= 1 && rect.bottom > 1) return [img.dataset.key, Math.round(rect.top)]; } return null; }"""


def _series(live_server, library, title, chapters):
    for episode in range(1, chapters + 1):
        make_chapter_zip(str(library / "naver" / title / f"{episode:03}.zip"), page_count=4, width=720, height=1300)
    assert httpx.post(f"{live_server}/api/rescan").status_code == 200
    series_id = httpx.get(f"{live_server}/api/series").json()[0]["id"]
    return series_id, [chapter["id"] for chapter in httpx.get(f"{live_server}/api/series/{series_id}/chapters").json()["chapters"]]


def _scroll_into(page, chapter_id):
    page.mouse.move(200, 400)
    for _ in range(400):
        if page.evaluate("() => currentChapterId") == chapter_id:
            return
        page.mouse.wheel(0, 300)
        page.wait_for_timeout(30)
    raise AssertionError("continuous reading did not reach the chapter")


def test_continuous_reading_releases_passed_chapters_without_moving_the_view(page, live_server, library):
    series_id, chapters = _series(live_server, library, "Long session", 5)
    page.set_viewport_size({"width": 400, "height": 800})
    page.goto(f"{live_server}/reader.html?series={series_id}")
    expect(page.locator('img[data-image-state="loaded"]').first).to_be_visible()
    page.evaluate("""() => { window.trims = []; const original = releasePassedChapters;
      releasePassedChapters = function () { const before = (%s)(); const count = loadedChapters.length; original();
        if (loadedChapters.length !== count) window.trims.push([before, (%s)()]); }; }""" % (TOP_VISIBLE, TOP_VISIBLE))

    _scroll_into(page, chapters[3])
    trims = page.evaluate("() => trims")
    assert trims and all(before == after for before, after in trims)
    mounted = page.evaluate("() => [...new Set([...document.querySelectorAll('#pages img')].map(img => img.dataset.chapter))]")
    assert mounted[:2] == chapters[2:4] and len(mounted) <= 3
    assert page.evaluate("() => loadedChapters.map(chapter => chapter.id)") == mounted

    page.mouse.wheel(0, 300)
    page.wait_for_timeout(200)
    assert page.evaluate("saveProgressNow()")
    saved = httpx.get(f"{live_server}/api/series/{series_id}/continue").json()
    assert saved["chapter_id"] == chapters[3]
    # Chapters read through in one continuous session are all marked read, not only the first one.
    read = [chapter["has_read"] for chapter in httpx.get(f"{live_server}/api/series/{series_id}/chapters").json()["chapters"]]
    assert read == [True, True, True, False, False]
    page.goto(f"{live_server}/reader.html?series={series_id}")
    page.wait_for_function("() => !document.getElementById('pages').classList.contains('positioning') && currentChapterId")
    assert page.evaluate("() => [currentChapterId, currentPageIndex]") == [saved["chapter_id"], saved["page_index"]]


def test_tab_opened_before_a_read_reset_does_not_restore_its_reading(page, live_server, library):
    series_id, chapters = _series(live_server, library, "Reset while open", 3)
    series_api = f"{live_server}/api/series/{series_id}"
    page.set_viewport_size({"width": 400, "height": 800})
    page.goto(f"{live_server}/reader.html?series={series_id}&chapter={chapters[1]}")
    expect(page.locator('img[data-image-state="loaded"]').first).to_be_visible()
    page.mouse.move(200, 400)
    page.mouse.wheel(0, 300)
    page.wait_for_timeout(200)
    assert page.evaluate("saveProgressNow()")
    assert httpx.get(f"{series_api}/continue").json()["chapter_id"] == chapters[1]
    old_url = page.url

    assert httpx.put(f"{series_api}/read-state", json={"scope": "all", "read": False}).json()["saved"]
    reloaded = []
    page.on("load", lambda loaded: reloaded.append(loaded.url))
    for _ in range(40):
        if reloaded:
            break
        page.mouse.wheel(0, 300)
        page.wait_for_timeout(100)
    assert reloaded and "chapter=" not in reloaded[0]
    page.wait_for_function("() => currentChapterId && document.querySelector('#pages img[data-image-state=loaded]')")
    assert page.evaluate("() => [currentChapterId, currentPageIndex]") == [chapters[0], 0]
    assert httpx.get(f"{series_api}/continue").json() == {"chapter_id": chapters[0], "page_index": 0}
    assert not any(chapter["has_read"] for chapter in httpx.get(f"{series_api}/chapters").json()["chapters"])

    # Reopening the address saved before the reset (e.g. a restored tab) starts from the reset position too.
    assert "read_state=" in old_url
    page.goto(old_url)
    page.wait_for_function("() => currentChapterId && document.querySelector('#pages img[data-image-state=loaded]')")
    assert page.evaluate("() => currentChapterId") == chapters[0]
