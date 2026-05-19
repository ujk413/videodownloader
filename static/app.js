const state = {
  info: null,
  eventSource: null,
  browserDownloadsStarted: new Set(),
};

const $ = (id) => document.getElementById(id);

const infoForm = $("infoForm");
const urlInput = $("urlInput");
const playlistInput = $("playlistInput");
const analyzeButton = $("analyzeButton");
const downloadButton = $("downloadButton");
const mediaCard = $("mediaCard");
const progressPanel = $("progressPanel");
const toolStatus = $("toolStatus");
const thumbnail = $("thumbnail");
const mediaTitle = $("mediaTitle");
const mediaMeta = $("mediaMeta");
const mediaSub = $("mediaSub");
const formatSelect = $("formatSelect");
const jobTitle = $("jobTitle");
const progressText = $("progressText");
const barFill = $("barFill");
const jobStatus = $("jobStatus");
const jobSpeed = $("jobSpeed");
const jobEta = $("jobEta");
const files = $("files");
const log = $("log");

function setBusy(isBusy, label = "Готов") {
  analyzeButton.disabled = isBusy;
  downloadButton.disabled = isBusy;
  toolStatus.textContent = label;
}

function showError(message) {
  toolStatus.textContent = "Ошибка";
  logLine(message);
  progressPanel.classList.remove("is-hidden");
  jobStatus.textContent = message;
  jobStatus.classList.add("is-error");
}

function logLine(message) {
  const text = String(message || "").trim();
  if (!text) return;
  log.textContent = `${text}\n${log.textContent}`.slice(0, 12000);
}

function fileUrl(job, file) {
  return `/downloads/${job.id}/${encodeURIComponent(file)}`;
}

function startBrowserDownload(job, file) {
  const link = document.createElement("a");
  link.href = fileUrl(job, file);
  link.download = file;
  link.rel = "noopener";
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function startBrowserDownloadsOnce(job) {
  if (job.status !== "done" || !job.files?.length || state.browserDownloadsStarted.has(job.id)) {
    return;
  }
  state.browserDownloadsStarted.add(job.id);
  logLine("Готово. Передаю файл в загрузки браузера.");
  setTimeout(() => {
    for (const [index, file] of job.files.entries()) {
      setTimeout(() => startBrowserDownload(job, file), index * 700);
    }
  }, 250);
}

function formatDuration(seconds) {
  if (!seconds) return "";
  const total = Number(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = Math.floor(total % 60);
  if (h) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function renderInfo(info) {
  state.info = info;
  mediaCard.classList.remove("is-hidden");
  thumbnail.src = info.thumbnail || "";
  thumbnail.style.display = info.thumbnail ? "block" : "none";
  mediaTitle.textContent = info.title || "Без названия";

  const bits = [];
  if (info.uploader) bits.push(info.uploader);
  if (info.duration) bits.push(formatDuration(info.duration));
  if (info.is_playlist) bits.push(`плейлист: ${info.entry_count || info.entries?.length || "несколько"} видео`);
  mediaMeta.textContent = bits.join(" · ") || "Видео найдено";
  mediaSub.textContent = info.is_playlist
    ? "Для плейлиста качество применится ко всем роликам."
    : "Выберите качество или аудио и запустите скачивание.";

  formatSelect.replaceChildren();
  for (const option of info.formats || []) {
    const el = document.createElement("option");
    el.value = option.format;
    el.dataset.kind = option.kind;
    el.textContent = option.label;
    formatSelect.appendChild(el);
  }
}

function renderJob(job) {
  progressPanel.classList.remove("is-hidden");
  jobTitle.textContent = job.title || "Загрузка";
  const progress = Math.max(0, Math.min(100, Number(job.progress || 0)));
  progressText.textContent = `${progress.toFixed(progress >= 99 ? 0 : 1)}%`;
  barFill.style.width = `${progress}%`;
  jobStatus.classList.toggle("is-error", job.status === "error");
  jobStatus.textContent = job.message || job.status;
  jobSpeed.textContent = job.speed ? `Скорость: ${job.speed}` : "";
  jobEta.textContent = job.eta ? `Осталось: ${job.eta}` : "";
  toolStatus.textContent =
    job.status === "done" ? "Готово" : job.status === "error" ? "Ошибка" : "Скачивается";

  if (job.message) logLine(job.message);
  files.replaceChildren();
  for (const file of job.files || []) {
    const link = document.createElement("a");
    link.href = fileUrl(job, file);
    link.textContent = `Скачать в браузер: ${file}`;
    link.download = file;
    files.appendChild(link);
  }
  startBrowserDownloadsOnce(job);

  if (job.status === "done" || job.status === "error") {
    setBusy(false, job.status === "done" ? "Готово" : "Ошибка");
  }
}

async function postJson(url, payload) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Запрос не удался");
  return data;
}

infoForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  log.textContent = "";
  jobStatus.classList.remove("is-error");
  const url = urlInput.value.trim();
  if (!url) return;
  setBusy(true, "Проверяю ссылку");
  try {
    const info = await postJson("/api/info", { url, playlist: playlistInput.checked });
    renderInfo(info);
    setBusy(false, "Ссылка готова");
  } catch (error) {
    setBusy(false, "Ошибка");
    showError(error.message);
  }
});

downloadButton.addEventListener("click", async () => {
  const url = urlInput.value.trim();
  const selected = formatSelect.selectedOptions[0];
  if (!url || !selected) return;

  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }

  files.replaceChildren();
  log.textContent = "";
  setBusy(true, "Запускаю");

  try {
    const payload = {
      url,
      title: state.info?.title || "Загрузка",
      playlist: playlistInput.checked,
      format: selected.value,
      kind: selected.dataset.kind || "video",
    };
    const data = await postJson("/api/download", payload);
    renderJob(data.job);
    const source = new EventSource(`/api/jobs/${data.job.id}/events`);
    state.eventSource = source;
    source.onmessage = (message) => {
      const event = JSON.parse(message.data);
      if (event.type === "job") renderJob(event.job);
      if (event.type === "end") source.close();
    };
    source.onerror = () => {
      logLine("Поток прогресса прервался. Скачивание на сервере может продолжаться.");
      source.close();
      setBusy(false, "Поток закрыт");
    };
  } catch (error) {
    setBusy(false, "Ошибка");
    showError(error.message);
  }
});
