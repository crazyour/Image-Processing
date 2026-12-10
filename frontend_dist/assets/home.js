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
const backgroundDropzone = document.querySelector("#background-dropzone");
const backgroundFileMeta = document.querySelector("#background-file-meta");
const backgroundProcess = document.querySelector("#background-process");
const backgroundStatus = document.querySelector("#background-status");
const backgroundSourcePreview = document.querySelector("#background-source-preview");
const backgroundResultPreview = document.querySelector("#background-result-preview");
const backgroundResultEmpty = document.querySelector("#background-result-empty");
const backgroundDownload = document.querySelector("#background-download");
const backgroundHistoryGrid = document.querySelector("#background-history-grid");
let selectedBackgroundFile = null;
let backgroundSourceUrl = "";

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

function chooseBackgroundFile(file) {
  if (!file) return;
  const extension = file.name.split(".").pop()?.toLowerCase();
  const supported = ["image/png", "image/jpeg", "image/webp"].includes(file.type)
    || (!file.type && ["png", "jpg", "jpeg", "webp"].includes(extension));
  if (!supported) {
    selectedBackgroundFile = null;
    backgroundProcess.disabled = true;
    setBackgroundStatus("仅支持 PNG、JPEG 或 WebP 图片。", "error");
    return;
  }
  if (file.size > 4_000_000) {
    selectedBackgroundFile = null;
    backgroundProcess.disabled = true;
    setBackgroundStatus("图片不能超过 4 MB。", "error");
    return;
  }
  selectedBackgroundFile = file;
  if (backgroundSourceUrl) URL.revokeObjectURL(backgroundSourceUrl);
  backgroundSourceUrl = URL.createObjectURL(file);
  backgroundSourcePreview.src = backgroundSourceUrl;
  backgroundSourcePreview.classList.remove("hidden");
  backgroundSourcePreview.previousElementSibling?.classList.add("hidden");
  backgroundFileMeta.textContent = `${file.name} · ${fileSize(file.size)}`;
  backgroundFileMeta.classList.remove("hidden");
  backgroundProcess.disabled = false;
  backgroundProcess.textContent = "生成透明 PNG";
  backgroundResultPreview.removeAttribute("src");
  backgroundResultPreview.classList.add("hidden");
  backgroundResultEmpty.classList.remove("hidden");
  backgroundDownload.classList.add("hidden");
  setBackgroundStatus("已准备好，可以开始处理。", "ready");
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

backgroundFile?.addEventListener("change", () => chooseBackgroundFile(backgroundFile.files?.[0]));
["dragenter", "dragover"].forEach(type => backgroundDropzone?.addEventListener(type, event => {
  event.preventDefault();
  backgroundDropzone.classList.add("is-dragging");
}));
["dragleave", "drop"].forEach(type => backgroundDropzone?.addEventListener(type, event => {
  event.preventDefault();
  backgroundDropzone.classList.remove("is-dragging");
}));
backgroundDropzone?.addEventListener("drop", event => chooseBackgroundFile(event.dataTransfer?.files?.[0]));

backgroundProcess?.addEventListener("click", async () => {
  if (!selectedBackgroundFile) return;
  backgroundProcess.disabled = true;
  backgroundProcess.textContent = "正在处理…";
  setBackgroundStatus("正在识别白色背景并生成透明 PNG…", "working");
  const form = new FormData();
  form.append("file", selectedBackgroundFile);
  try {
    const item = await api("/api/background-removal", {method: "POST", body: form});
    backgroundResultPreview.src = `${item.file_url}?v=${Date.now()}`;
    backgroundResultPreview.classList.remove("hidden");
    backgroundResultEmpty.classList.add("hidden");
    backgroundDownload.href = item.file_url;
    backgroundDownload.classList.remove("hidden");
    setBackgroundStatus("已生成并保存到你的个人记录。", "success");
    await loadBackgroundHistory();
  } catch (error) {
    setBackgroundStatus(error.message, "error");
  } finally {
    backgroundProcess.disabled = false;
    backgroundProcess.textContent = "重新生成透明 PNG";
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
