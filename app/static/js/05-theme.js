// 다크/라이트 전환 — 처음 테마는 index.html의 <head> 스크립트가 정한다(직접 고른 값, 없으면 기기 설정).
// (index.html에서 파일 이름 순서대로 로드된다 — 클래식 스크립트라 최상위 선언은 전역으로 공유된다)
const THEME_KEY = "webtoonTheme";
const themeToggle = document.getElementById("theme-toggle");

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const dark = theme === "dark";
  themeToggle.setAttribute("aria-pressed", String(dark));
  themeToggle.textContent = dark ? "라이트 모드" : "다크 모드";
}

applyTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
themeToggle.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  try { localStorage.setItem(THEME_KEY, next); } catch (_) { /* 이번 화면에만 적용 */ }
  applyTheme(next);
});
// 직접 고르지 않았으면 기기 설정이 바뀔 때 따라간다.
window.matchMedia?.("(prefers-color-scheme: dark)").addEventListener?.("change", (event) => {
  let saved = null;
  try { saved = localStorage.getItem(THEME_KEY); } catch (_) { /* follow the device */ }
  if (!saved) applyTheme(event.matches ? "dark" : "light");
});
