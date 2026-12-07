// 설정 > 뷰어·연동 > "서재 관리" — 예전 뷰어 첫 화면(/viewer/)에만 있던 서재 설정을 같은 주소의 뷰어 API로 다룬다.
// (index.html에서 파일 이름 순서대로 로드된다 — 클래식 스크립트라 최상위 선언은 전역으로 공유된다)

let librarySettingsPath = null;

function librarySettingsFetch(path, options = {}) {
  return fetch(`${librarySettingsPath}${path}`, { credentials: "same-origin", redirect: "manual", cache: "no-store", ...options });
}

async function librarySettingsJson(path, options) {
  const response = await librarySettingsFetch(path, options);
  if (response.status === 401 || response.status === 403 || response.type === "opaqueredirect") throw new Error("서재 인증이 필요합니다.");
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `서재 요청 실패 (${response.status})`);
  return data;
}

function librarySettingWrite(key, value) {
  return librarySettingsJson(`/api/settings/${key}`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ value }),
  });
}

async function loadLibrarySettings() {
  const card = document.getElementById("settings-card-library");
  try {
    const config = await apiCall("/api/viewer/config");
    const path = String(config.public_path || "");
    if (!config.enabled || !/^\/(?!\/)[A-Za-z0-9_/-]+$/.test(path)) return card.classList.add("hidden");
    librarySettingsPath = path.replace(/\/+$/, "");
  } catch (_) {
    return card.classList.add("hidden");
  }
  card.classList.remove("hidden");
  document.getElementById("library-backup-download").href = `${librarySettingsPath}/api/backup`;
  const [status, scope, overlap] = await Promise.allSettled([
    librarySettingsJson("/api/scan-status"),
    librarySettingsJson("/api/settings/reader_settings_scope"),
    librarySettingsJson("/api/settings/overlap_precompute_enabled"),
  ]);
  document.getElementById("library-scan-status").textContent = status.status === "fulfilled"
    ? (status.value.last_scan_at ? `마지막 스캔: ${status.value.last_scan_at}` : "아직 스캔 기록이 없습니다.") : status.reason.message;
  document.getElementById("library-reader-scope").value = scope.value?.value === "per_series" ? "per_series" : "global";
  document.getElementById("library-overlap-precompute").checked = overlap.value?.value !== "false";
  renderLibraryFolders();
}

function libraryFolderRow(folder, included) {
  const row = document.createElement("div");
  row.className = "library-folder-row";
  const name = document.createElement("span");
  name.textContent = `${folder.platform} / ${folder.series}`;
  const button = makeButton(included ? "제외" : "다시 추가", async () => {
    button.disabled = true;
    try {
      await librarySettingsJson(`/api/series-folders/${included ? "exclude" : "include"}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ platform: folder.platform, series: folder.series }),
      });
      await renderLibraryFolders();
    } catch (error) {
      button.disabled = false;
      document.getElementById("library-scan-status").textContent = error.message;
    }
  });
  button.type = "button";
  button.setAttribute("aria-label", `${name.textContent} ${included ? "스캔에서 제외" : "다시 스캔에 추가"}`);
  row.append(name, button);
  return row;
}

async function renderLibraryFolders() {
  const included = document.getElementById("library-folders-included");
  const excluded = document.getElementById("library-folders-excluded");
  try {
    const data = await librarySettingsJson("/api/series-folders");
    for (const [element, folders, isIncluded, empty] of [[included, data.included, true, "스캔하는 폴더가 없습니다."],
      [excluded, data.excluded, false, "제외한 폴더가 없습니다."]]) {
      element.replaceChildren(...folders.map((folder) => libraryFolderRow(folder, isIncluded)));
      if (!folders.length) element.textContent = empty;
    }
  } catch (error) {
    included.textContent = `폴더 목록을 불러오지 못했습니다. ${error.message}`;
    excluded.replaceChildren();
  }
}

document.getElementById("btn-library-rescan").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const status = document.getElementById("library-scan-status");
  button.disabled = true;
  status.textContent = "스캔 중… 라이브러리가 크면 몇 분 걸릴 수 있습니다.";
  try {
    const result = await librarySettingsJson("/api/rescan", { method: "POST" });
    status.textContent = `스캔 완료 · 웹툰 ${result.series_count}개`;
    renderLibraryFolders();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

document.getElementById("library-reader-scope").addEventListener("change", async (event) => {
  try {
    await librarySettingWrite("reader_settings_scope", event.target.value);
  } catch (error) {
    document.getElementById("library-scan-status").textContent = error.message;
  }
});

document.getElementById("library-overlap-precompute").addEventListener("change", async (event) => {
  try {
    await librarySettingWrite("overlap_precompute_enabled", String(event.target.checked));
  } catch (error) {
    event.target.checked = !event.target.checked;
    document.getElementById("library-scan-status").textContent = error.message;
  }
});

document.getElementById("btn-library-restore").addEventListener("click", () => document.getElementById("library-restore-file").click());
document.getElementById("library-restore-file").addEventListener("change", async (event) => {
  const input = event.target;
  const file = input.files[0];
  const result = document.getElementById("library-backup-result");
  if (!file) return;
  if (!confirm("지금 서재의 읽음 진행률과 설정을 백업 파일 내용으로 덮어씁니다. 계속할까요?")) {
    input.value = "";
    return;
  }
  try {
    const data = JSON.parse(await file.text());
    const restored = await librarySettingsJson("/api/restore", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    result.textContent = ["서재 백업을 복원했습니다.", ...(restored.warnings || [])].join(" ");
    loadLibrarySettings();
  } catch (error) {
    result.textContent = `복원하지 못했습니다. ${error instanceof SyntaxError ? "백업 파일(JSON)이 올바른지 확인해주세요." : error.message}`;
  } finally {
    input.value = "";
  }
});
