const { makeApp, idle, ok, done } = require("./harness");

// 예전 뷰어 첫 화면(/viewer/)에만 있던 서재 관리 기능을 내 서재와 설정에서 쓸 수 있는지 확인한다.
(async () => {
  const config = { enabled: true, public_path: "/viewer", reader_url: "/viewer/reader.html" };
  const series = [
    { id: "a1", platform: "naver", title: "가 읽는중", chapter_count: 5, unread_count: 2, reading_now: false, list: "reading", latest_update: 3 },
    { id: "b2", platform: "naver", title: "나 안읽음", chapter_count: 4, unread_count: 4, reading_now: false, list: "later", latest_update: 2 },
    { id: "c3", platform: "kakao", title: "다 완독", chapter_count: 3, unread_count: 0, reading_now: false, latest_update: 1 },
  ];
  const routes = {
    "/api/naver-list": [], "/api/settings/kakao-webtoons-enabled": { enabled: true },
    "/api/workflow/status": { progress: { state: "idle" }, subscriptions: [] },
    "/api/viewer/config": config,
    "/viewer/api/series": () => series,
    "/viewer/api/series/a1/chapters": { id: "a1", chapters: [{ id: "x1", label: "1화", has_read: true }, { id: "x2", label: "2화", has_read: false }] },
    "/viewer/api/scan-status": { last_scan_at: "2026-12-07 20:00", platforms: ["naver"] },
    "/viewer/api/settings/reader_settings_scope": { value: "per_series" },
    "/viewer/api/settings/overlap_precompute_enabled": { value: "false" },
    "/viewer/api/series-folders": { included: [{ platform: "naver", series: "가 읽는중" }], excluded: [{ platform: "naver", series: "잡폴더" }] },
    "/viewer/api/rescan": { series_count: 3 },
  };
  const { w, run, calls } = makeApp(routes); await idle();
  const $ = (id) => w.document.getElementById(id);
  const cards = () => [...$("library-grid").querySelectorAll(".library-card")].map((card) => card.dataset.seriesId);
  const change = (id, value) => { $(id).value = value; $(id).dispatchEvent(new w.Event("change")); };
  const writes = () => calls.filter((call) => call.method !== "GET").map((call) => [call.method, call.url, call.body && JSON.parse(call.body)]);

  $("workspace-library").click(); await idle();
  ok(cards().join() === "a1,b2,c3", "기본은 목록·상태 구분 없이 전부 표시");
  change("library-list", "later");
  ok(cards().join() === "b2", "나중에 읽기 목록만 보기");
  change("library-list", "reading");
  ok(cards().join() === "a1,c3", "목록 값이 없는 작품은 정주행 중으로 취급");
  change("library-list", "");
  for (const [state, expected] of [["unread", "b2"], ["reading", "a1"], ["done", "c3"]]) {
    change("library-state", state);
    ok(cards().join() === expected, `읽음 상태 필터: ${state}`);
  }
  change("library-state", "");

  ok($("library-actions").classList.contains("hidden"), "선택 모드가 아니면 일괄 관리 버튼을 숨김");
  $("library-select-mode").click();
  ok(!$("library-actions").classList.contains("hidden") && $("library-grid").querySelectorAll(".library-select").length === 3
    && [...$("library-actions").querySelectorAll("[data-library-action]")].every((b) => b.disabled), "선택 모드는 카드마다 체크박스를 두고, 고르기 전에는 동작 버튼을 막음");
  $("library-grid").querySelector('[data-series-id="b2"]').click();
  ok($("library-selected-count").textContent === "1개 선택" && $("library-detail").classList.contains("hidden"), "선택 모드에서 카드를 누르면 상세로 가지 않고 선택만 함");
  w.document.querySelector('[data-library-action="read"]').click(); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["PUT", "/viewer/api/series/b2/read-state", { scope: "all", read: true }])
    && $("library-select-mode").getAttribute("aria-pressed") === "false" && $("library-status").textContent.includes("1개 작품을 읽음으로 표시"), "선택한 작품을 전체 읽음으로 표시하고 선택 모드를 끝냄");

  $("library-select-mode").click();
  $("library-select-visible").click();
  w.document.querySelector('[data-library-action="later"]').click(); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["PUT", "/viewer/api/series-lists", { series_ids: ["a1", "b2", "c3"], list: "later" }]), "보이는 작품 전체를 나중에 읽기로 옮김");

  $("library-grid").querySelector('[data-series-id="a1"] .library-title-button').click(); await idle();
  const marks = [...$("library-episodes").querySelectorAll(".library-episode-mark")].map((b) => b.textContent);
  ok(marks.join() === "여기까지 읽음,여기부터 안 읽음", "회차마다 이 회차까지 읽음/여기부터 안 읽음 버튼(최신순)");
  $("library-episodes").querySelector(".library-episode-mark").click(); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["PUT", "/viewer/api/series/a1/read-state", { scope: "chapter", read: true, chapter_id: "x2" }])
    && !$("library-detail").classList.contains("hidden"), "회차 읽음 표시는 뷰어와 같은 규칙으로 저장하고 상세 화면을 유지");

  const before = writes().length;
  run("window.__lib = loadLibrarySettings();"); await w.__lib; await idle();
  ok(!$("settings-card-library").classList.contains("hidden") && $("library-scan-status").textContent.includes("2026-12-07 20:00")
    && $("library-reader-scope").value === "per_series" && !$("library-overlap-precompute").checked
    && $("library-backup-download").getAttribute("href") === "/viewer/api/backup", "설정의 서재 관리 카드에 현재 뷰어 설정을 표시");
  ok($("library-folders-included").textContent.includes("가 읽는중") && $("library-folders-excluded").textContent.includes("잡폴더") && writes().length === before, "폴더 목록을 보여 주기만 하고 아무것도 바꾸지 않음");
  $("library-folders-excluded").querySelector("button").click(); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["POST", "/viewer/api/series-folders/include", { platform: "naver", series: "잡폴더" }]), "제외한 폴더를 다시 추가");
  change("library-reader-scope", "global"); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["PUT", "/viewer/api/settings/reader_settings_scope", { value: "global" }]), "리더 설정 범위 저장");
  $("library-overlap-precompute").click(); await idle();
  ok(JSON.stringify(writes().at(-1)) === JSON.stringify(["PUT", "/viewer/api/settings/overlap_precompute_enabled", { value: "true" }]), "겹침 사전 계산 켜기 저장");
  $("btn-library-rescan").click(); await idle();
  ok(writes().at(-1)[1] === "/viewer/api/rescan" && $("library-scan-status").textContent.includes("웹툰 3개"), "수동 재스캔 결과 표시");

  routes["/api/viewer/config"] = { enabled: false };
  run("window.__lib = loadLibrarySettings();"); await w.__lib; await idle();
  ok($("settings-card-library").classList.contains("hidden"), "통합 뷰어가 없으면 서재 관리 카드를 숨김");
  w.close();
  done();
})();
