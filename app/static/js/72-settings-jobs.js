// 설정: 수동 실행 + 진행상황, 실행 이력
// (index.html에서 파일 이름 순서대로 로드된다 — 클래식 스크립트라 최상위 선언은 전역으로 공유된다)
// ── 설정: 수동 실행 + 진행상황 ────────────────────────────

let jobPollTimer = null;

let helpLoaded = false;

async function loadHelpPage() {
  // README는 앱을 쓰다가 바뀔 일이 없어서, 탭을 열 때마다 다시 안 받고 세션 중엔
  // 한 번만 가져온다.
  if (helpLoaded) return;
  const container = document.getElementById("help-content");
  try {
    const res = await fetch("/api/help");
    if (!res.ok) throw new Error(`불러오기 실패 (${res.status})`);
    container.innerHTML = await res.text();
    helpLoaded = true;
  } catch (e) {
    container.innerHTML = `<p>도움말을 불러오지 못했습니다: ${escapeHtml(e.message)}</p>`;
  }
}

async function loadSettingsPage() {
  const scheduleSave = document.getElementById("btn-save-settings");
  scheduleSave.disabled = true;
  try {
    const schedules = await apiCall("/api/settings");
    for (const jobId of SCHEDULE_JOB_IDS) {
      const block = document.querySelector(`.schedule-block[data-job="${jobId}"] .schedule-controls`);
      block.innerHTML = "";
      block.appendChild(jobId === "download_job" ? buildDownloadScheduleEditor(schedules[jobId]) : buildScheduleControls(jobId, schedules[jobId]));
    }
    scheduleSave.disabled = false;
    document.getElementById("settings-save-result").textContent = "";
  } catch (e) {
    document.getElementById("settings-save-result").textContent = e.message;
  }
  loadDiscordSettings();
  loadWebtoonServerUrl();
  loadViewerScanSettings();
  loadLibrarySettings();
  loadReportSettings();
  loadAppPublicBaseUrl();
  loadUnregisteredNewEpisodesToggle();
  loadKakaoWebtoonsEnabledToggle();
  loadKakaoPageCookieStatus();
  loadNaverCookieStatus();
  loadKakaoRentalAutoSetting();
  loadWaitfreeSyncSetting();
  loadDownloadPacing();
  loadDownloadRoots();
  loadAuthorAutoRegisterSetting();
  loadAutoSubscribeSetting();
  loadUnsubscribeHistoryList();
}

function autoSubscribeStatus(enabled) {
  return enabled ? "저장된 상태: 자동 구독 켜짐 — 등록된 작가·태그의 새 작품을 자동 구독할 수 있습니다." : "저장된 상태: 자동 구독 꺼짐 — 새 구독은 직접 추가할 때만 등록됩니다.";
}

function autoSubscribeControls(disabled) {
  ["auto-subscribe-toggle", "btn-save-auto-subscribe", "auto-subscribe-scope", "auto-subscribe-latest"].forEach((id) => document.getElementById(id).disabled = disabled);
}
function updateAutoSubscribeScope() {
  document.getElementById("auto-subscribe-latest-label").classList.toggle("hidden", document.getElementById("auto-subscribe-scope").value !== "latest");
}
document.getElementById("auto-subscribe-scope").addEventListener("change", updateAutoSubscribeScope);

async function loadAutoSubscribeSetting() {
  const input = document.getElementById("auto-subscribe-toggle");
  const result = document.getElementById("auto-subscribe-save-result");
  autoSubscribeControls(true);
  try {
    const [data, scope] = await Promise.all([apiCall("/api/settings/auto-subscribe"), apiCall("/api/settings/auto-subscribe-scope")]);
    if (!["future", "latest", "all"].includes(scope.mode)) throw new Error("자동 구독 범위를 확인하지 못했습니다.");
    document.getElementById("auto-subscribe-scope").value = scope.mode;
    document.getElementById("auto-subscribe-latest").value = scope.latest_count || 3;
    updateAutoSubscribeScope();
    if (typeof data.enabled !== "boolean") throw new Error("자동 구독 상태를 확인하지 못했습니다.");
    input.checked = data.enabled;
    result.classList.remove("error");
    result.textContent = autoSubscribeStatus(data.enabled);
    autoSubscribeControls(false);
  } catch (e) {
    result.classList.add("error");
    result.textContent = `${e.message} 설정 화면을 다시 열어 확인해주세요.`;
  }
}

document.getElementById("btn-save-auto-subscribe").addEventListener("click", async () => {
  const input = document.getElementById("auto-subscribe-toggle");
  const result = document.getElementById("auto-subscribe-save-result");
  autoSubscribeControls(true);
  result.classList.remove("error");
  try {
    const data = await apiCall("/api/settings/auto-subscribe", { method: "POST", body: JSON.stringify({ enabled: input.checked, scope: { mode: document.getElementById("auto-subscribe-scope").value, latest_count: Number(document.getElementById("auto-subscribe-latest").value) } }) });
    if (typeof data.enabled !== "boolean") throw new Error("자동 구독 저장 결과를 확인하지 못했습니다.");
    input.checked = data.enabled;
    result.textContent = `저장했습니다. ${autoSubscribeStatus(data.enabled)}`;
  } catch (e) {
    result.classList.add("error");
    result.textContent = `저장하지 못했습니다. 화면의 선택은 아직 적용되지 않았습니다. ${e.message}`;
  } finally {
    autoSubscribeControls(false);
  }
});

async function loadAuthorAutoRegisterSetting() {
  const controls = ["author-auto-register-toggle", "btn-save-author-auto-register"].map((id) => document.getElementById(id));
  const result = document.getElementById("author-auto-register-save-result");
  controls.forEach((control) => control.disabled = true);
  try {
    const data = await apiCall("/api/settings/author-auto-register");
    if (typeof data.enabled !== "boolean") throw new Error("작가 추적 설정을 확인하지 못했습니다.");
    document.getElementById("author-auto-register-toggle").checked = data.enabled;
    controls.forEach((control) => control.disabled = false);
    result.textContent = "";
  } catch (e) {
    result.textContent = `${e.message} 설정 화면을 다시 열어 확인해주세요. 저장은 차단했습니다.`;
  }
}

document.getElementById("btn-save-author-auto-register").addEventListener("click", async () => {
  const resultEl = document.getElementById("author-auto-register-save-result");
  resultEl.textContent = "";
  try {
    await apiCall("/api/settings/author-auto-register", {
      method: "POST",
      body: JSON.stringify({ enabled: document.getElementById("author-auto-register-toggle").checked }),
    });
    resultEl.style.color = "";
    resultEl.textContent = "저장했습니다.";
  } catch (e) {
    resultEl.textContent = e.message;
  }
});

const HISTORY_STATUS_LABEL = { unsubscribed: "구독해제", unregistered: "미등록(전체목록에만)", excluded: "제외됨" };

async function loadUnsubscribeHistoryList() {
  const listEl = document.getElementById("unsubscribe-history-list");
  try {
    const rows = await apiCall("/api/webtoons/history-only");
    listEl.innerHTML = "";
    if (rows.length === 0) {
      listEl.innerHTML = '<p class="chip-empty-message">초기화할 이력이 없습니다.</p>';
      return;
    }
    for (const w of rows) {
      const entry = document.createElement("div");
      entry.className = "job-history-entry";
      const summary = document.createElement("div");
      summary.className = "job-history-summary";
      const nameSpan = document.createElement("span");
      nameSpan.className = "job-history-name";
      nameSpan.textContent = w.title;
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = HISTORY_STATUS_LABEL[w.status] || w.status;
      summary.appendChild(nameSpan);
      summary.appendChild(badge);
      const resetBtn = makeButton("초기화", async () => {
        if (!confirm(`"${w.title}"의 구독 이력을 초기화합니다 (되돌릴 수 없음). 계속할까요?`)) return;
        try {
          await apiCall(`/api/webtoons/${w.title_id}`, { method: "DELETE" });
          entry.remove();
        } catch (e) {
          alert(e.message);
        }
      });
      summary.appendChild(resetBtn);
      entry.appendChild(summary);
      listEl.appendChild(entry);
    }
  } catch (e) {
    listEl.innerHTML = `<p class="error">${escapeHtml(e.message)}</p>`;
  }
}

document.getElementById("btn-register-unsubscribed").addEventListener("click", async () => {
  const resultEl = document.getElementById("register-unsubscribed-result");
  const titleId = document.getElementById("register-unsubscribed-title-id").value.trim();
  if (!titleId) return;
  resultEl.textContent = "";
  try {
    const wt = await apiCall(`/api/webtoons/${titleId}/register-unsubscribed`, { method: "POST" });
    resultEl.style.color = "";
    resultEl.textContent = `"${wt.title}"을(를) 구독해제 상태로 등록했습니다.`;
    document.getElementById("register-unsubscribed-title-id").value = "";
    loadUnsubscribeHistoryList();
  } catch (e) {
    resultEl.textContent = e.message;
  }
});


async function loadManualRunPage() {
  await refreshJobStatus();
  startJobPolling();
  loadArchiveManualSelectList();
  await resumeArchiveJobStatusIfRunning();
}

async function loadHistoryPage() {
  // 다운로드/실행/아카이빙 이력을 한 탭에 모아뒀으니, 세 개를 한 번에 로드한다.
  loadEpisodeHistory(1);
  loadJobHistoryPage();
  loadArchiveHistory(1);
}

async function loadJobHistoryPage() {
  await loadJobHistoryRetentionDays();
  await loadJobHistory();
}

const JOB_NAME_LABEL = { discovery: "신작 스캔", download: "다운로드", manual: "수동 다운로드", registry: "작가/태그 재동기화", subscription: "구독/작가 등록", metadata_sync: "메타 동기화", report: "다운로드 리포트", quick_scan: "빠른 상태 스캔" };
const JOB_OUTCOME_LABEL = {
  idle: "대기", running: "실행 중", success: "완료", error: "실패", partial: "일부 미처리", cancelled: "중단",
  queued: "실행 대기", blocked_auth: "인증 대기", blocked_storage: "저장소 대기", retry_wait: "재확인 대기", expired: "복구 기한 만료",
  waitfree_pending: "기다무 확인 대기",
};
const DOWNLOAD_PLATFORM_LABEL = { naver: "네이버", kakao: "카카오페이지" };
const DOWNLOAD_TITLE_OUTCOME_LABEL = {
  saved: "파일 저장", up_to_date: "새 회차 없음", deferred: "구독 해제로 중단", failed: "다운로드 실패",
  waitfree_waiting: "충전·무료 전환 대기", waitfree_checking: "기다무 열람권 확인 대기",
  ticket_required: "대여권 필요", blocked_auth: "인증 대기", retry_wait: "재확인 대기",
};
const DOWNLOAD_SOURCE_LABEL = {
  public_free: "공개 무료로 받음", entitled: "기존 열람권으로 받음",
  waitfree: "기다무로 받음", rental_ticket: "대여권으로 받음",
};

function renderDownloadTitleResults(titles) {
  return (titles || []).map((title) => {
    const totals = {};
    let indexed = 0;
    for (const episode of title.episodes) {
      totals[episode.source] = (totals[episode.source] || 0) + 1;
      if (episode.indexed) indexed++;
    }
    const parts = [DOWNLOAD_TITLE_OUTCOME_LABEL[title.outcome] || title.outcome];
    for (const [source, count] of Object.entries(totals)) {
      parts.push(`${DOWNLOAD_SOURCE_LABEL[source] || source} ${count}회차`);
    }
    if (title.episodes.length) {
      if (indexed === title.episodes.length) parts.push("서재 반영 완료");
      else if (indexed) parts.push(`서재 반영 ${indexed}/${title.episodes.length}회차`);
      else parts.push("서재 반영 확인 대기");
    }
    return `<div class="log-line"><strong>${escapeHtml(title.title)}</strong> · ${escapeHtml(parts.join(" · "))}</div>`;
  }).join("");
}

async function loadJobHistory() {
  const container = document.getElementById("job-history-list");
  container.innerHTML = "<p>불러오는 중...</p>";
  try {
    const history = await apiCall("/api/jobs/history");
    container.innerHTML = "";
    if (history.length === 0) {
      container.innerHTML = "<p>아직 실행된 기록이 없습니다.</p>";
      return;
    }
    for (const entry of history) {
      const wrap = document.createElement("div");
      wrap.className = "job-history-entry";

      const slot = entry.download_details?.slot;
      const startedLabel = slot
        ? `${formatKoreanTime(new Date(slot.scheduled_at * 1000).toISOString())} 예약`
        : entry.started_at ? formatKoreanTime(entry.started_at) : "";
      const name = slot
        ? `정기 다운로드 · ${DOWNLOAD_PLATFORM_LABEL[slot.platform] || slot.platform}`
        : JOB_NAME_LABEL[entry.job_name] || entry.job_name;
      const summary = document.createElement("div");
      summary.className = "job-history-summary";
      summary.innerHTML = `
        <span class="job-history-name">${escapeHtml(name)}</span>
        <span class="job-history-time">${escapeHtml(startedLabel || "")}</span>
        <span class="badge job-${escapeHtml(entry.status)}">${escapeHtml(JOB_OUTCOME_LABEL[entry.status] || entry.status)}</span>
      `;
      if (entry.id != null) {
        const deleteBtn = makeButton("삭제", async (ev) => {
          ev.stopPropagation();
          await apiCall(`/api/jobs/history/${entry.id}`, { method: "DELETE" });
          loadJobHistory();
        });
        deleteBtn.className = "job-history-delete-btn";
        summary.appendChild(deleteBtn);
      }

      const logEl = document.createElement("div");
      logEl.className = "job-log";

      summary.addEventListener("click", () => {
        wrap.classList.toggle("expanded");
        if (wrap.classList.contains("expanded") && !logEl.dataset.rendered) {
          const titles = renderDownloadTitleResults(entry.download_details?.titles);
          const timing = slot ? `<div class="log-line">${escapeHtml(startedLabel)}${entry.finished_at
            ? ` · 실제 시작 ${escapeHtml(formatKoreanTime(entry.started_at))}`
            : ""}</div>` : "";
          const retry = slot?.retry_at
            ? `<div class="log-line">다음 확인 ${escapeHtml(formatKoreanTime(new Date(slot.retry_at * 1000).toISOString()))}</div>`
            : "";
          logEl.innerHTML = timing + retry + titles + entry.log
            .map((line) => {
              const sep = line.indexOf(" — ");
              const ts = sep >= 0 ? line.slice(0, sep) : "";
              const msg = sep >= 0 ? line.slice(sep + 3) : line;
              const timeLabel = ts ? formatKoreanTimeOnly(ts) : "";
              const isError = /오류|실패/.test(msg);
              return `<div class="log-line${isError ? " log-error" : ""}"><span class="log-time">${escapeHtml(timeLabel)}</span>${escapeHtml(msg)}</div>`;
            })
            .join("");
          logEl.dataset.rendered = "true";
        }
      });

      wrap.appendChild(summary);
      wrap.appendChild(logEl);
      container.appendChild(wrap);
    }
  } catch (e) {
    container.innerHTML = `<p class="error">${escapeHtml(e.message)}</p>`;
  }
}

document.getElementById("btn-refresh-history").addEventListener("click", loadJobHistory);

document.getElementById("btn-clear-job-history").addEventListener("click", async () => {
  if (!confirm("실행 이력을 전부 지웁니다. 계속할까요?")) return;
  await apiCall("/api/jobs/history", { method: "DELETE" });
  loadJobHistory();
});

async function loadJobHistoryRetentionDays() {
  try {
    const data = await apiCall("/api/jobs/history/retention-days");
    document.getElementById("job-history-retention-days").value = data.retention_days || "";
  } catch (e) {
    // 조용히 무시
  }
}

document.getElementById("btn-save-job-history-retention").addEventListener("click", async () => {
  const resultEl = document.getElementById("job-history-retention-result");
  resultEl.textContent = "";
  const days = Number(document.getElementById("job-history-retention-days").value) || 0;
  try {
    await apiCall("/api/jobs/history/retention-days", { method: "POST", body: JSON.stringify({ retention_days: days }) });
    resultEl.style.color = "";
    resultEl.textContent = days > 0 ? "저장했습니다." : "자동삭제 껐습니다.";
  } catch (e) {
    resultEl.textContent = e.message;
  }
});

document.getElementById("btn-run-discovery").addEventListener("click", async () => {
  await apiCall("/api/jobs/discovery/run", { method: "POST" });
  await refreshJobStatus();
});

document.getElementById("btn-run-quick-scan").addEventListener("click", async () => {
  await apiCall("/api/jobs/quick-scan/run", { method: "POST" });
  await refreshJobStatus();
});

document.getElementById("btn-run-download").addEventListener("click", async () => {
  const target = document.getElementById("run-download-target").value;
  await apiCall(`/api/jobs/download/run${target ? `?target=${target}` : ""}`, { method: "POST" });
  await refreshJobStatus();
});

document.getElementById("btn-run-metadata-sync").addEventListener("click", async () => {
  await apiCall("/api/metadata/sync", { method: "POST" });
  await refreshJobStatus();
});

document.getElementById("btn-run-report").addEventListener("click", async () => {
  await apiCall("/api/jobs/report/run", { method: "POST" });
  await refreshJobStatus();
});

// ── 다운로드 속도 조절(작품당 한 번에 받을 회차 / 배치 사이 쉬는 시간) ─────────────────────

function renderDownloadPacing(data) {
  document.getElementById("pacing-cap").value = data.max_new_episodes_per_title;
  document.getElementById("pacing-rest").value = data.batch_rest_minutes;
  document.getElementById("btn-reset-pacing").disabled = !data.customized;
  document.getElementById("pacing-default-note").textContent =
    `기본값: 작품당 ${data.default_max_new_episodes_per_title}회차, 쉬는 시간 ${data.default_batch_rest_minutes}분` + (data.customized ? " (지금은 바꾼 값을 쓰는 중)" : " (지금은 기본값을 쓰는 중)");
}

async function loadDownloadPacing() {
  const controls = ["pacing-cap", "pacing-rest", "btn-save-pacing", "btn-reset-pacing"].map((id) => document.getElementById(id));
  controls.forEach((control) => control.disabled = true);
  try {
    const data = await apiCall("/api/settings/download-pacing");
    if (!Number.isInteger(data.max_new_episodes_per_title) || !Number.isFinite(data.batch_rest_minutes)) throw new Error("다운로드 속도 설정을 확인하지 못했습니다.");
    controls.forEach((control) => control.disabled = false);
    renderDownloadPacing(data);
    document.getElementById("pacing-save-result").textContent = "";
  } catch (e) {
    document.getElementById("pacing-save-result").textContent = `${e.message} 설정 화면을 다시 열어 확인해주세요. 저장은 차단했습니다.`;
  }
}

// 서버로 보내기 전에 입력을 검사한다(서버도 같은 범위를 검사하므로, 여기서는 빠른 안내용). 맞으면 null, 아니면 이유.
function validateDownloadPacingInput(capText, restText) {
  const cap = Number(capText);
  if (capText.trim() === "" || !Number.isInteger(cap) || cap < 0 || cap > 200) return "작품당 한 번에 받을 회차는 0~200 사이의 정수여야 합니다(0은 제한 없음).";
  const rest = Number(restText);
  if (restText.trim() === "" || Number.isNaN(rest) || rest < 0.5 || rest > 120) return "쉬는 시간은 0.5~120분(30초 이상) 사이여야 합니다.";
  return null;
}

document.getElementById("btn-save-pacing").addEventListener("click", async () => {
  const resultEl = document.getElementById("pacing-save-result");
  const capText = document.getElementById("pacing-cap").value;
  const restText = document.getElementById("pacing-rest").value;
  const problem = validateDownloadPacingInput(capText, restText);
  if (problem) {
    resultEl.textContent = problem;
    return;
  }
  resultEl.textContent = "";
  try {
    const data = await apiCall("/api/settings/download-pacing", {
      method: "POST",
      body: JSON.stringify({ max_new_episodes_per_title: Number(capText), batch_rest_minutes: Number(restText) }),
    });
    renderDownloadPacing(data);
    resultEl.textContent = "저장했습니다. 다음 배치부터 바로 적용됩니다.";
  } catch (e) {
    resultEl.textContent = e.message;
  }
});

document.getElementById("btn-reset-pacing").addEventListener("click", async () => {
  const resultEl = document.getElementById("pacing-save-result");
  resultEl.textContent = "";
  try {
    renderDownloadPacing(await apiCall("/api/settings/download-pacing", { method: "DELETE" }));
    resultEl.textContent = "기본값으로 되돌렸습니다.";
  } catch (e) {
    resultEl.textContent = e.message;
  }
});

