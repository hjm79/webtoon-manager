const { makeApp, idle, ok, done } = require("./harness");

(async () => {
  const { w } = makeApp({ "/api/naver-list": [], "/api/workflow/status": { progress: { state: "idle" }, subscriptions: [] } }); await idle();
  const root = w.document.documentElement, toggle = w.document.getElementById("theme-toggle");
  ok(root.dataset.theme === "light" && toggle.textContent === "다크 모드" && toggle.getAttribute("aria-pressed") === "false", "기기 설정을 알 수 없으면 라이트로 시작");
  toggle.click();
  ok(root.dataset.theme === "dark" && w.localStorage.getItem("webtoonTheme") === "dark" && toggle.textContent === "라이트 모드" && toggle.getAttribute("aria-pressed") === "true", "다크 모드로 바꾸고 선택을 기억");
  toggle.click();
  ok(root.dataset.theme === "light" && w.localStorage.getItem("webtoonTheme") === "light", "다시 라이트로");
  w.close();
  done();
})();
