// 실행 이력 목록 — 구독 이력(subscription)이 "구독/작가 등록"으로 표시되고, 작가 등록 결과 줄이 그대로 보인다.
const { makeApp, sleep, idle, ok, done } = require("./harness");
(async () => {
  const slot = { platform: "kakao", scheduled_at: Date.parse("2026-10-18T18:00:00Z") / 1000 };
  const history = [{ id: 1, job_name: "subscription", started_at: "2026-10-18T01:00:00+00:00", finished_at: "2026-10-18T01:00:00+00:00", status: "success",
    log: ["2026-10-18T01:00:00+00:00 — [카카오] 작품 — 구독", "2026-10-18T01:00:00+00:00 — [카카오] 작품 — 원작자 등록: 원작가(신규)"] },
  { id: 2, job_name: "download", status: "partial", log: [], download_details: { slot, titles: [
    { title: "정상 회차", outcome: "waitfree_waiting", episodes: [
      { number: 2, source: "public_free", indexed: true },
      { number: 3, source: "waitfree", indexed: true },
    ] },
    { title: "<img src=x>", outcome: "failed", episodes: [{ number: 4, source: "public_free", indexed: false }] },
    { title: "열람권 확인 중", outcome: "waitfree_checking", episodes: [] },
  ] } },
  { id: null, job_name: "download", status: "queued", log: [], download_details: { slot } }];
  const { w, run } = makeApp({ "/api/jobs/history": history, "/api/settings/kakao-webtoons-enabled": { enabled: false }, "/api/settings/webtoon-server": { webtoon_server_url: "" } });
  await idle();
  run("loadJobHistory();");
  await idle();
  const list = w.document.getElementById("job-history-list");
  ok(list.querySelector(".job-history-name").textContent === "구독/작가 등록", "구독 이력의 이름 표시: " + list.querySelector(".job-history-name").textContent);
  list.querySelector(".job-history-summary").click();
  ok(list.textContent.includes("원작자 등록: 원작가(신규)"), "작가 등록 결과 줄이 보임");
  const [, download, queued] = list.querySelectorAll(".job-history-entry");
  download.querySelector(".job-history-summary").click();
  for (const label of ["정기 다운로드 · 카카오페이지", "공개 무료로 받음 1회차", "기다무로 받음 1회차",
    "서재 반영 완료", "충전·무료 전환 대기", "다운로드 실패", "서재 반영 확인 대기", "기다무 열람권 확인 대기"]) {
    ok(download.textContent.includes(label), label);
  }
  ok(!download.querySelector("img"), "works titles are escaped");
  ok(queued.textContent.includes("실행 대기") && !queued.querySelector(".job-history-delete-btn"), "live slot has status and no history delete");
  done();
})();
