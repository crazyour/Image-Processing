const LOCK_ICON = '<svg aria-hidden="true" viewBox="0 0 24 24"><rect x="5" y="10" width="14" height="10" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>';
const accountName = document.querySelector("#account-name");
const adminEntry = document.querySelector("#admin-entry");
const logoutButton = document.querySelector("#logout");
const accessMessage = document.querySelector("#access-message");
const passwordEntry = document.querySelector("#password-entry");
const passwordDialog = document.querySelector("#password-dialog");
const passwordForm = document.querySelector("#password-form");
const passwordMessage = document.querySelector("#password-message");
const backgroundFile = document.querySelector("#background-file");
const backgroundFolder = document.querySelector("#background-folder");
const backgroundDropzone = document.querySelector("#background-dropzone");
const backgroundFileMeta = document.querySelector("#background-file-meta");
const backgroundBatchQueue = document.querySelector("#background-batch-queue");
const backgroundBatchProgress = document.querySelector("#background-batch-progress");
const backgroundBatchList = document.querySelector("#background-batch-list");
const backgroundProcess = document.querySelector("#background-process");
const backgroundStatus = document.querySelector("#background-status");
const backgroundSourcePreview = document.querySelector("#background-source-preview");
const backgroundResultPreview = document.querySelector("#background-result-preview");
const backgroundResultEmpty = document.querySelector("#background-result-empty");
const backgroundDownload = document.querySelector("#background-download");
const backgroundHistoryGrid = document.querySelector("#background-history-grid");
let selectedBackgroundFiles = [];
let completedBackgroundItems = [];
let backgroundSourceUrl = "";
let backgroundBatchRunning = false;

async function api(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", ...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || "请求未完成");
    error.status = response.status;
    throw error;
  }
  return data;
}

function showAccessMessage(text) {
  if (!accessMessage) return;
  accessMessage.textContent = text;
  accessMessage.classList.remove("hidden");
}

function featureTitle(element, catalog) {
  const heading = element.querySelector("strong")?.textContent?.trim();
  if (heading) return heading;
  const key = (element.dataset.features || "").split(",")[0].trim();
  return catalog[key] || "该功能";
}

function lockElement(element, catalog) {
  const title = featureTitle(element, catalog);
  element.classList.add("is-locked");
  element.setAttribute("aria-disabled", "true");
  element.setAttribute("title", `${title} 尚未开通，请联系管理员分配权限`);
  element.removeAttribute("href");
  if (element.classList.contains("feature-card")) {
    const lock = document.createElement("span");
    lock.className = "lock-icon";
    lock.setAttribute("aria-hidden", "true");
    lock.innerHTML = LOCK_ICON;
    element.append(lock);
  }
  element.addEventListener("click", event => {
    event.preventDefault();
    showAccessMessage(`“${title}”尚未开通，请联系管理员分配权限。`);
  });
}

function applyPermissions(user, catalog) {
  const granted = new Set([
    ...(user.role === "admin" ? Object.keys(catalog) : (user.features || [])),
  ]);
  document.querySelectorAll("[data-features]").forEach(element => {
    const required = (element.dataset.features || "").split(",").map(value => value.trim()).filter(Boolean);
    if (!required.length || required.some(feature => granted.has(feature))) return;
    lockElement(element, catalog);
  });
}

function renderAccount(user) {
  if (accountName) accountName.textContent = user.role === "admin" ? `${user.name} · 管理员` : user.name;
  if (adminEntry && user.role === "admin") adminEntry.classList.remove("hidden");
}

function fileSize(bytes) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function setBackgroundStatus(message, state = "") {
  if (!backgroundStatus) return;
  backgroundStatus.textContent = message;
  backgroundStatus.dataset.state = state;
}

function isSupportedBackgroundFile(file) {
  const extension = file.name.split(".").pop()?.toLowerCase();
  return ["image/png", "image/jpeg", "image/webp"].includes(file.type)
    || (!file.type && ["png", "jpg", "jpeg", "webp"].includes(extension));
}

function backgroundFileName(file) {
  return file.webkitRelativePath || file.name;
}

function renderBackgroundQueue() {
  backgroundBatchList.replaceChildren();
  selectedBackgroundFiles.forEach((file, index) => {
    const row = document.createElement("li");
    row.dataset.state = "waiting";
    const number = document.createElement("span");
    number.textContent = String(index + 1).padStart(2, "0");
    const name = document.createElement("span");
    name.textContent = backgroundFileName(file);
    name.title = backgroundFileName(file);
    const status = document.createElement("b");
    status.textContent = "等待";
    row.append(number, name, status);
    backgroundBatchList.append(row);
  });
  backgroundBatchProgress.textContent = `0 / ${selectedBackgroundFiles.length}`;
  backgroundBatchQueue.classList.toggle("hidden", selectedBackgroundFiles.length < 2);
}

function updateBackgroundQueue(index, state, label) {
  const row = backgroundBatchList.children[index];
  if (!row) return;
  row.dataset.state = state;
  row.querySelector("b").textContent = label;
  if (state === "working") row.scrollIntoView({block: "nearest"});
}

function previewBackgroundSource(file) {
  if (backgroundSourceUrl) URL.revokeObjectURL(backgroundSourceUrl);
  backgroundSourceUrl = URL.createObjectURL(file);
  backgroundSourcePreview.src = backgroundSourceUrl;
  backgroundSourcePreview.classList.remove("hidden");
  backgroundSourcePreview.previousElementSibling?.classList.add("hidden");
}

function chooseBackgroundFiles(fileList) {
  if (backgroundBatchRunning) return;
  const candidates = Array.from(fileList || []).filter(isSupportedBackgroundFile);
  if (!candidates.length) {
    selectedBackgroundFiles = [];
    backgroundProcess.disabled = true;
    setBackgroundStatus("仅支持 PNG、JPEG 或 WebP 图片。", "error");
    return;
  }
  if (candidates.length > 30) {
    selectedBackgroundFiles = [];
    backgroundProcess.disabled = true;
    setBackgroundStatus(`一次最多处理 30 张图片，当前选择了 ${candidates.length} 张。`, "error");
    return;
  }
  const oversized = candidates.find(file => file.size > 4_000_000);
  if (oversized) {
    selectedBackgroundFiles = [];
    backgroundProcess.disabled = true;
    setBackgroundStatus(`“${backgroundFileName(oversized)}”超过 4 MB，请压缩后重试。`, "error");
    return;
  }
  selectedBackgroundFiles = candidates.sort((left, right) => (
    backgroundFileName(left).localeCompare(backgroundFileName(right), "zh-CN", {numeric: true})
  ));
  completedBackgroundItems = [];
  previewBackgroundSource(selectedBackgroundFiles[0]);
  const totalBytes = selectedBackgroundFiles.reduce((sum, file) => sum + file.size, 0);
  backgroundFileMeta.textContent = selectedBackgroundFiles.length === 1
    ? `${backgroundFileName(selectedBackgroundFiles[0])} · ${fileSize(totalBytes)}`
    : `已按名称排序 ${selectedBackgroundFiles.length} 张 · 共 ${fileSize(totalBytes)}`;
  backgroundFileMeta.classList.remove("hidden");
  renderBackgroundQueue();
  backgroundProcess.disabled = false;
  backgroundProcess.textContent = selectedBackgroundFiles.length === 1
    ? "开始抠图" : `按顺序抠图 ${selectedBackgroundFiles.length} 张`;
  backgroundResultPreview.removeAttribute("src");
  backgroundResultPreview.classList.add("hidden");
  backgroundResultEmpty.textContent = "处理后在这里查看";
  backgroundResultEmpty.classList.remove("hidden");
  backgroundDownload.classList.add("hidden");
  backgroundDownload.dataset.mode = "";
  setBackgroundStatus(
    selectedBackgroundFiles.length === 1
      ? "已准备好，可以开始处理。"
      : `已准备好，将按显示顺序逐张处理 ${selectedBackgroundFiles.length} 张图片。`,
    "ready",
  );
}

function historyCard(item) {
  const article = document.createElement("article");
  article.className = "background-history-item";
  const preview = document.createElement("div");
  preview.className = "background-history-preview checkerboard";
  const image = document.createElement("img");
  image.src = item.file_url;
  image.alt = `${item.original_name} 的透明背景结果`;
  image.loading = "lazy";
  preview.append(image);
  const details = document.createElement("div");
  details.className = "background-history-details";
  const name = document.createElement("strong");
  name.textContent = item.original_name;
  name.title = item.original_name;
  const meta = document.createElement("span");
  const date = new Date(item.created_at * 1000);
  meta.textContent = `${item.width} × ${item.height} · ${date.toLocaleDateString("zh-CN")}`;
  const download = document.createElement("a");
  download.href = item.file_url;
  download.download = "";
  download.textContent = "下载";
  details.append(name, meta, download);
  article.append(preview, details);
  return article;
}

async function loadBackgroundHistory() {
  if (!backgroundHistoryGrid) return;
  try {
    const data = await api("/api/background-removal/items");
    backgroundHistoryGrid.replaceChildren();
    if (!data.items?.length) {
      const empty = document.createElement("p");
      empty.className = "background-history-empty";
      empty.textContent = "还没有记录，处理后的 PNG 会自动保存在这里。";
      backgroundHistoryGrid.append(empty);
      return;
    }
    data.items.forEach(item => backgroundHistoryGrid.append(historyCard(item)));
  } catch (error) {
    backgroundHistoryGrid.innerHTML = "";
    const empty = document.createElement("p");
    empty.className = "background-history-empty is-error";
    empty.textContent = error.message;
    backgroundHistoryGrid.append(empty);
  }
}

backgroundFile?.addEventListener("change", () => chooseBackgroundFiles(backgroundFile.files));
backgroundFolder?.addEventListener("change", () => chooseBackgroundFiles(backgroundFolder.files));
["dragenter", "dragover"].forEach(type => backgroundDropzone?.addEventListener(type, event => {
  event.preventDefault();
  backgroundDropzone.classList.add("is-dragging");
}));
["dragleave", "drop"].forEach(type => backgroundDropzone?.addEventListener(type, event => {
  event.preventDefault();
  backgroundDropzone.classList.remove("is-dragging");
}));
backgroundDropzone?.addEventListener("drop", event => chooseBackgroundFiles(event.dataTransfer?.files));

backgroundProcess?.addEventListener("click", async () => {
  if (!selectedBackgroundFiles.length || backgroundBatchRunning) return;
  backgroundBatchRunning = true;
  completedBackgroundItems = [];
  backgroundProcess.disabled = true;
  backgroundFile.disabled = true;
  backgroundFolder.disabled = true;
  backgroundDropzone.classList.add("is-processing");
  backgroundResultEmpty.textContent = "正在处理…";
  setBackgroundStatus(`AI 正在按顺序处理 1 / ${selectedBackgroundFiles.length}…`, "working");
  let failed = 0;
  try {
    for (let index = 0; index < selectedBackgroundFiles.length; index += 1) {
      const file = selectedBackgroundFiles[index];
      previewBackgroundSource(file);
      updateBackgroundQueue(index, "working", "处理中");
      backgroundBatchProgress.textContent = `${index} / ${selectedBackgroundFiles.length}`;
      backgroundProcess.textContent = `正在处理 ${index + 1} / ${selectedBackgroundFiles.length}`;
      setBackgroundStatus(
        `正在处理第 ${index + 1} 张：${backgroundFileName(file)}`,
        "working",
      );
      const form = new FormData();
      form.append("file", file);
      try {
        const item = await api("/api/background-removal", {method: "POST", body: form});
        completedBackgroundItems.push(item);
        updateBackgroundQueue(index, "done", "完成");
        backgroundResultPreview.src = `${item.file_url}?v=${Date.now()}`;
        backgroundResultPreview.classList.remove("hidden");
        backgroundResultEmpty.classList.add("hidden");
      } catch (error) {
        failed += 1;
        updateBackgroundQueue(index, "error", "失败");
      }
      backgroundBatchProgress.textContent = `${index + 1} / ${selectedBackgroundFiles.length}`;
    }
    if (completedBackgroundItems.length === 1) {
      backgroundDownload.href = completedBackgroundItems[0].file_url;
      backgroundDownload.download = "";
      backgroundDownload.dataset.mode = "single";
      backgroundDownload.textContent = "下载 PNG";
      backgroundDownload.classList.remove("hidden");
    } else if (completedBackgroundItems.length > 1) {
      backgroundDownload.href = "#";
      backgroundDownload.removeAttribute("download");
      backgroundDownload.dataset.mode = "batch";
      backgroundDownload.textContent = `批量下载 ZIP（${completedBackgroundItems.length} 张）`;
      backgroundDownload.classList.remove("hidden");
    }
    const complete = completedBackgroundItems.length;
    setBackgroundStatus(
      failed
        ? `处理完成：成功 ${complete} 张，失败 ${failed} 张。成功结果已保存。`
        : `${complete} 张图片已全部抠图并保存到个人记录。`,
      failed ? "error" : "success",
    );
    if (complete) await loadBackgroundHistory();
  } finally {
    backgroundBatchRunning = false;
    backgroundProcess.disabled = false;
    backgroundFile.disabled = false;
    backgroundFolder.disabled = false;
    backgroundDropzone.classList.remove("is-processing");
    backgroundProcess.textContent = selectedBackgroundFiles.length > 1 ? "重新批量抠图" : "重新抠图";
  }
});

backgroundDownload?.addEventListener("click", async event => {
  if (backgroundDownload.dataset.mode !== "batch") return;
  event.preventDefault();
  if (!completedBackgroundItems.length || backgroundDownload.classList.contains("is-busy")) return;
  backgroundDownload.classList.add("is-busy");
  backgroundDownload.textContent = "正在打包…";
  try {
    const response = await fetch("/api/background-removal/download", {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ids: completedBackgroundItems.map(item => item.id)}),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.message || "批量下载未完成");
    }
    const url = URL.createObjectURL(await response.blob());
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "subject-cutouts.zip";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setBackgroundStatus(`已打包下载 ${completedBackgroundItems.length} 张透明 PNG。`, "success");
  } catch (error) {
    setBackgroundStatus(error.message, "error");
  } finally {
    backgroundDownload.classList.remove("is-busy");
    backgroundDownload.textContent = `批量下载 ZIP（${completedBackgroundItems.length} 张）`;
  }
});

logoutButton?.addEventListener("click", async () => {
  logoutButton.disabled = true;
  try {
    await api("/api/auth/logout", {method: "POST"});
    location.href = "/login";
  } catch (_) {
    logoutButton.disabled = false;
  }
});

function closePasswordDialog() {
  passwordDialog.close();
  passwordForm.reset();
  passwordMessage.classList.add("hidden");
  passwordMessage.textContent = "";
}

passwordEntry?.addEventListener("click", () => {
  passwordForm.reset();
  passwordMessage.classList.add("hidden");
  passwordDialog.showModal();
  passwordForm.elements.current_password.focus();
});
document.querySelector("#password-dialog-close")?.addEventListener("click", closePasswordDialog);
document.querySelector("#password-cancel")?.addEventListener("click", closePasswordDialog);
passwordDialog?.addEventListener("click", event => {
  if (event.target === passwordDialog) closePasswordDialog();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && passwordDialog?.open) closePasswordDialog();
});

passwordForm?.addEventListener("submit", async event => {
  event.preventDefault();
  const values = new FormData(passwordForm);
  const currentPassword = values.get("current_password");
  const newPassword = values.get("new_password");
  const confirmPassword = values.get("confirm_password");
  if (newPassword !== confirmPassword) {
    passwordMessage.textContent = "两次输入的新密码不一致";
    passwordMessage.classList.remove("hidden");
    return;
  }
  const submit = passwordForm.querySelector('button[type="submit"]');
  submit.disabled = true;
  try {
    await api("/api/auth/password", {
      method: "POST",
      body: JSON.stringify({current_password: currentPassword, new_password: newPassword}),
    });
    closePasswordDialog();
    showAccessMessage("密码已修改，其它设备需要重新登录。");
  } catch (error) {
    passwordMessage.textContent = error.message;
    passwordMessage.classList.remove("hidden");
  } finally {
    submit.disabled = false;
  }
});

if (new URLSearchParams(location.search).has("denied")) {
  showAccessMessage("当前账号没有访问该功能的权限，请联系管理员开通。");
}

api("/api/auth/me")
  .then(data => {
    renderAccount(data.user);
    applyPermissions(data.user, data.feature_catalog || {});
    loadBackgroundHistory();
  })
  .catch(error => {
    if (error.status === 401) {
      location.href = `/login?next=${encodeURIComponent(location.pathname)}`;
      return;
    }
    showAccessMessage(error.message);
  });
