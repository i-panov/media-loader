const TOKEN_KEY = "media_loader_token";
const POLL_FALLBACK_MS = 2000;

const fallbackConfig = {
  auth_required: true,
  default_video_format: "mp4",
  default_audio_format: "mp3",
  quality_levels: ["240p", "360p", "480p", "720p", "1080p", "1440p", "2160p"],
  video_formats: ["mp4", "mkv"],
  audio_formats: ["m4a", "mp3", "opus", "original"],
};

const el = {
  form: document.querySelector("#download-form"),
  url: document.querySelector("#url"),
  options: document.querySelector("#options"),
  modeVideo: document.querySelector("#mode-video"),
  modeAudio: document.querySelector("#mode-audio"),
  videoFormat: document.querySelector("#video-format"),
  audioFormat: document.querySelector("#audio-format"),
  videoFormatField: document.querySelector("#video-format-field"),
  audioFormatField: document.querySelector("#audio-format-field"),
  quality: document.querySelector("#quality"),
  qualityField: document.querySelector("#quality-field"),
  scope: document.querySelector("#scope"),
  episodeList: document.querySelector("#episode-list"),
  selectionCard: document.querySelector("#selection-card"),
  selectionTitle: document.querySelector("#selection-title"),
  selectionCount: document.querySelector("#selection-count"),
  selectionMeta: document.querySelector("#selection-meta"),
  selectionList: document.querySelector("#selection-list"),
  selectionStart: document.querySelector("#selection-start"),
  selectionAll: document.querySelector("#selection-all"),
  selectionCancel: document.querySelector("#selection-cancel"),
  selectionError: document.querySelector("#selection-error"),
  startButton: document.querySelector("#start-button"),
  formError: document.querySelector("#form-error"),
  statusCard: document.querySelector("#status-card"),
  statusLabel: document.querySelector("#status-label"),
  statusBadge: document.querySelector("#status-badge"),
  mediaTitle: document.querySelector("#media-title"),
  mediaMeta: document.querySelector("#media-meta"),
  progress: document.querySelector("#progress"),
  progressText: document.querySelector("#progress-text"),
  startedAt: document.querySelector("#started-at"),
  statusDetail: document.querySelector("#status-detail"),
  downloadLink: document.querySelector("#download-link"),
  resetButton: document.querySelector("#reset-button"),
  tokenToggle: document.querySelector("#token-toggle"),
  tokenPanel: document.querySelector("#token-panel"),
  tokenInput: document.querySelector("#token"),
  tokenSave: document.querySelector("#token-save"),
  tokenClear: document.querySelector("#token-clear"),
};

const state = {
  config: fallbackConfig,
  token: readToken(),
  controller: null,
  previewController: null,
  generation: 0,
  timer: null,
  running: false,
  request: null,
  preview: null,
  errors: 0,
};

function readToken() {
  try {
    return localStorage.getItem(TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

function writeToken(value) {
  state.token = value;
  try {
    if (value) {
      localStorage.setItem(TOKEN_KEY, value);
    } else {
      localStorage.removeItem(TOKEN_KEY);
    }
  } catch {
    return;
  }
  updateTokenUi();
}

function updateTokenUi() {
  el.tokenToggle.textContent = state.token ? "Токен •" : "Токен";
  el.tokenInput.placeholder = state.token ? "Токен сохранён" : "mlk_...";
}

function setTokenPanel(open) {
  el.tokenPanel.hidden = !open;
  el.tokenToggle.setAttribute("aria-expanded", String(open));
  if (open) {
    el.tokenInput.focus();
  }
}

function showFormError(message) {
  el.formError.textContent = message;
  el.formError.hidden = !message;
}

function setBusy(busy) {
  el.startButton.disabled = busy;
  el.startButton.textContent = busy ? "Загрузка…" : "Загрузить";
}

function authHeaders() {
  return state.token ? { Authorization: `Bearer ${state.token}` } : {};
}

async function loadConfig() {
  try {
    const response = await fetch("/ui/config");
    if (!response.ok) {
      throw new Error("config unavailable");
    }
    return await response.json();
  } catch {
    return fallbackConfig;
  }
}

function fillSelect(select, values, selected) {
  select.replaceChildren();
  for (const value of values) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value.toUpperCase();
    select.append(option);
  }
  if (selected && values.includes(selected)) {
    select.value = selected;
  }
}

function fillConfig(config) {
  state.config = config;
  fillSelect(el.videoFormat, config.video_formats, config.default_video_format);
  fillSelect(el.audioFormat, config.audio_formats, config.default_audio_format);

  el.quality.replaceChildren();
  const maximum = document.createElement("option");
  maximum.value = "";
  maximum.textContent = "Максимум";
  el.quality.append(maximum);
  for (const quality of config.quality_levels) {
    const option = document.createElement("option");
    option.value = quality;
    option.textContent = quality.toUpperCase();
    el.quality.append(option);
  }
}

function isAudioFormat(value) {
  return state.config.audio_formats.includes(value);
}

function syncMode() {
  const audio = el.modeAudio.checked;
  el.videoFormatField.hidden = audio;
  el.audioFormatField.hidden = !audio;
  el.qualityField.hidden = audio;
  el.quality.disabled = audio;
}

function paramsFromForm() {
  const audio = el.modeAudio.checked;
  const params = new URLSearchParams();
  params.set("url", el.url.value.trim());
  params.set("audio_only", audio ? "1" : "0");
  params.set("format", audio ? el.audioFormat.value : el.videoFormat.value);
  params.set("scope", el.scope.value);
  if (!audio && el.quality.value) {
    params.set("quality", el.quality.value);
  }
  return params;
}

function writeLocation(params) {
  const target = `/ui?${params.toString()}`;
  history.pushState({}, "", target);
}

function applyLocation() {
  const params = new URLSearchParams(location.search);
  const url = params.get("url") || "";
  const rawFormat = (params.get("format") || "").toLowerCase();
  const scope = params.get("scope") || "auto";
  el.scope.value = ["auto", "episode", "season", "series"].includes(scope)
    ? scope
    : "auto";
  const audio = ["1", "true", "yes"].includes(
    (params.get("audio_only") || "").toLowerCase(),
  ) || isAudioFormat(rawFormat);

  el.url.value = url;
  el.modeAudio.checked = audio;
  el.modeVideo.checked = !audio;

  if (audio) {
    el.audioFormat.value = state.config.audio_formats.includes(rawFormat)
      ? rawFormat
      : state.config.default_audio_format;
    el.quality.value = "";
  } else {
    el.videoFormat.value = state.config.video_formats.includes(rawFormat)
      ? rawFormat
      : state.config.default_video_format;
    const quality = params.get("quality") || "";
    el.quality.value = state.config.quality_levels.includes(quality)
      ? quality
      : "";
  }
  syncMode();
  return url;
}

function formatDuration(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    return "";
  }
  const seconds = Math.round(value);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  if (hours) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${
      String(rest).padStart(2, "0")
    }`;
  }
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function formatSpeed(value) {
  if (typeof value !== "number" || value <= 0) {
    return "";
  }
  if (value >= 1024 * 1024) {
    return `${(value / (1024 * 1024)).toFixed(1)} MB/s`;
  }
  if (value >= 1024) {
    return `${(value / 1024).toFixed(0)} KB/s`;
  }
  return `${value.toFixed(0)} B/s`;
}

function statusText(status) {
  return {
    queued: "В очереди",
    waiting_for_source: "Ждёт источник",
    downloading_source: "Скачивание",
    processing: "Обработка",
    ready: "Готово",
    failed: "Ошибка",
  }[status] || status;
}

function stageText(stage) {
  return {
    queued: "В очереди",
    waiting: "Ожидание источника",
    downloading: "Скачивание",
    merging: "Сборка контейнера",
    remuxing: "Ремукс",
    transcoding: "Перекодирование",
    extracting: "Извлечение аудио",
    finalizing: "Финализация",
    collection: "Скачивание серий",
    ready: "Готово",
    failed: "Ошибка",
  }[stage] || stage;
}

function detailText(data) {
  if (data.status === "failed") {
    return data.error || "Не удалось выполнить запрос";
  }
  if (data.collection) {
    const done = (data.episodes_ready || 0) + (data.episodes_failed || 0);
    if (data.status === "ready") {
      const suffix = data.partial
        ? `, с ошибкой: ${data.episodes_failed || 0}`
        : "";
      return `Готово: ${data.episodes_ready || 0} из ${
        data.episodes_total || 0
      } серий${suffix}.`;
    }
    if (data.current) {
      const label = episodeLabel(data.current.season, data.current.episode);
      return `${label} · ${stageText(data.current.stage)} · ${done} из ${
        data.episodes_total || 0
      }`;
    }
    return `Скачивание серий: ${done} из ${data.episodes_total || 0}`;
  }
  if (data.status === "ready") {
    return "Файл готов к скачиванию.";
  }
  if (data.status === "waiting_for_source") {
    return "Этот источник уже скачивается другим запросом.";
  }
  if (data.status === "queued") {
    return "Задача в очереди.";
  }
  const progress = data.progress || {};
  const speed = formatSpeed(progress.speed_bps);
  if (speed) {
    return `${stageText(data.stage)} · ${speed}`;
  }
  return stageText(data.stage);
}

function renderMeta(data) {
  const parts = [];
  const duration = formatDuration(data.duration);
  if (duration) {
    parts.push(duration);
  }
  if (data.format) {
    parts.push(String(data.format).toUpperCase());
  }
  const quality = data.actual_quality || data.source_quality;
  if (quality) {
    parts.push(quality);
  }
  if (data.source_cached) {
    parts.push("из кэша");
  }
  el.mediaMeta.textContent = parts.join(" · ");
  el.mediaMeta.hidden = parts.length === 0;
}

function renderCollectionMeta(data) {
  const parts = [];
  if (data.season) {
    parts.push(`Сезон ${data.season}`);
  } else if ((data.seasons || []).length > 1) {
    parts.push(`Сезонов: ${data.seasons.length}`);
  }
  if (data.episodes_total) {
    parts.push(`${data.episodes_total} серий`);
  }
  if (data.format) {
    parts.push(String(data.format).toUpperCase());
  }
  if (data.quality) {
    parts.push(String(data.quality));
  }
  el.mediaMeta.textContent = parts.join(" · ");
  el.mediaMeta.hidden = parts.length === 0;
}

function episodeLabel(season, episode) {
  if (typeof episode !== "number") {
    return "";
  }
  const episodePart = `E${String(episode).padStart(2, "0")}`;
  if (typeof season === "number" && season > 0) {
    return `S${String(season).padStart(2, "0")}${episodePart}`;
  }
  return episodePart;
}

function renderStatus(data) {
  el.statusCard.hidden = false;
  el.statusCard.dataset.status = data.status || "queued";
  el.statusLabel.textContent = stageText(data.stage || data.status);
  el.statusBadge.textContent = statusText(data.status);
  el.mediaTitle.textContent = data.collection && data.series?.title
    ? data.series.title
    : data.title || "Загрузка";
  if (data.collection) {
    renderCollectionMeta(data);
  } else {
    renderMeta(data);
  }
  el.episodeList.hidden = true;

  const progress = data.progress || {};
  const percent = typeof progress.percent === "number"
    ? Math.max(0, Math.min(100, progress.percent))
    : null;
  if (percent === null) {
    el.progress.removeAttribute("value");
    el.progressText.textContent = "…";
  } else {
    el.progress.value = percent;
    el.progressText.textContent = `${percent.toFixed(percent < 10 ? 1 : 0)}%`;
  }

  el.startedAt.textContent = data.started_at_local || "";
  el.statusDetail.textContent = detailText(data);
  el.downloadLink.hidden = true;
}

function renderCollection(data) {
  renderStatus({ ...data, status: "ready", stage: "ready" });
  el.progress.value = 100;
  el.progressText.textContent = "100%";
  el.statusLabel.textContent = "Готово";
  el.statusBadge.textContent = data.partial ? "Частично" : "Готово";
  el.statusCard.dataset.status = "ready";
  el.statusDetail.textContent = detailText({ ...data, status: "ready" });
  renderEpisodes(data.episodes || []);
  el.episodeList.hidden = false;
  setBusy(false);
  state.running = false;
}

function renderEpisodes(episodes) {
  el.episodeList.replaceChildren();
  let currentSeason = null;
  for (const episode of episodes) {
    if (
      typeof episode.season === "number" && episode.season !== currentSeason
    ) {
      currentSeason = episode.season;
      const heading = document.createElement("p");
      heading.className = "episode-season";
      heading.textContent = `Сезон ${currentSeason}`;
      el.episodeList.append(heading);
    }
    const row = document.createElement("div");
    row.className = "episode";
    const label = document.createElement("span");
    label.className = "episode-number";
    label.textContent = episodeLabel(episode.season, episode.episode);
    const title = document.createElement("span");
    title.className = "episode-title";
    title.textContent = episode.title || "Серия";
    title.title = title.textContent;
    row.append(label, title);
    if (episode.status === "ready" && episode.download_url) {
      const link = document.createElement("a");
      link.className = "primary button-link";
      link.href = episode.download_url;
      link.textContent = "Скачать";
      if (episode.filename) {
        link.download = episode.filename;
      }
      row.append(link);
    } else if (episode.status === "failed" || episode.status === "expired") {
      const error = document.createElement("span");
      error.className = "episode-error";
      error.textContent = "Ошибка";
      error.title = episode.error || "";
      row.append(error);
    } else {
      const pending = document.createElement("span");
      pending.className = "episode-status";
      pending.textContent = statusText(episode.status);
      row.append(pending);
    }
    el.episodeList.append(row);
  }
}

function hideSelection() {
  el.selectionCard.hidden = true;
  el.selectionError.hidden = true;
  el.selectionError.textContent = "";
}

function selectionBoxes() {
  return [...el.selectionList.querySelectorAll("input[type=checkbox]")];
}

function updateSelectionCount() {
  const boxes = selectionBoxes();
  const checked = boxes.filter((box) => box.checked).length;
  el.selectionCount.textContent = `${checked}/${boxes.length}`;
  el.selectionStart.disabled = checked === 0;
  el.selectionAll.textContent = checked === boxes.length
    ? "Снять все"
    : "Выбрать все";
}

function renderSelection() {
  const data = state.preview.data;
  el.selectionCard.hidden = false;
  el.selectionTitle.textContent = data.series?.title || "Серии";
  const meta = [];
  if (data.season) {
    meta.push(`Сезон ${data.season}`);
  } else if ((data.seasons || []).length > 1) {
    meta.push(`Сезонов: ${data.seasons.length}`);
  }
  if (data.episodes_total) {
    meta.push(`${data.episodes_total} серий`);
  }
  if (data.format) {
    meta.push(String(data.format).toUpperCase());
  }
  if (data.quality) {
    meta.push(String(data.quality));
  }
  el.selectionMeta.textContent = meta.join(" · ");
  el.selectionList.replaceChildren();

  let currentSeason = null;
  for (const episode of data.episodes || []) {
    if (
      typeof episode.season === "number" && episode.season !== currentSeason
    ) {
      currentSeason = episode.season;
      const heading = document.createElement("p");
      heading.className = "episode-season";
      heading.textContent = `Сезон ${currentSeason}`;
      el.selectionList.append(heading);
    }
    const row = document.createElement("label");
    row.className = "episode selection-episode";
    const check = document.createElement("input");
    check.type = "checkbox";
    check.className = "episode-check";
    check.checked = true;
    check.value = String(episode.episode);
    check.addEventListener("change", updateSelectionCount);
    const number = document.createElement("span");
    number.className = "episode-number";
    number.textContent = episodeLabel(episode.season, episode.episode);
    const title = document.createElement("span");
    title.className = "episode-title";
    title.textContent = episode.title || "Серия";
    title.title = title.textContent;
    row.append(check, number, title);
    el.selectionList.append(row);
  }
  el.selectionError.hidden = true;
  el.selectionError.textContent = "";
  updateSelectionCount();
}

function selectionError(message) {
  el.selectionError.textContent = message;
  el.selectionError.hidden = !message;
}

function startSelectedEpisodes() {
  if (!state.preview) {
    return;
  }
  const boxes = selectionBoxes();
  const selected = boxes
    .filter((box) => box.checked)
    .map((box) => Number.parseInt(box.value, 10))
    .filter((value) => Number.isInteger(value) && value > 0)
    .sort((left, right) => left - right);
  if (!selected.length) {
    selectionError("Выберите хотя бы одну серию.");
    return;
  }
  const params = new URLSearchParams(state.preview.params.toString());
  params.set("scope", "season");
  if (selected.length < boxes.length) {
    params.set("episodes", selected.join(","));
  } else {
    params.delete("episodes");
  }
  hideSelection();
  state.preview = null;
  writeLocation(params);
  startRequest(params);
}

function toggleAllEpisodes() {
  const boxes = selectionBoxes();
  const allChecked = boxes.length > 0 && boxes.every((box) => box.checked);
  for (const box of boxes) {
    box.checked = !allChecked;
  }
  updateSelectionCount();
}

function renderReady(data) {
  hideSelection();
  state.preview = null;
  if (Array.isArray(data.episodes)) {
    renderCollection(data);
    return;
  }
  renderStatus({ ...data, status: "ready", stage: "ready" });
  el.progress.value = 100;
  el.progressText.textContent = "100%";
  el.statusLabel.textContent = "Готово";
  el.statusBadge.textContent = "Готово";
  el.statusCard.dataset.status = "ready";
  el.downloadLink.href = data.download_url;
  if (data.filename) {
    el.downloadLink.download = data.filename;
  } else {
    el.downloadLink.removeAttribute("download");
  }
  el.downloadLink.hidden = false;
  el.downloadLink.focus();
  setBusy(false);
  state.running = false;
}

function renderError(message) {
  hideSelection();
  state.preview = null;
  el.statusCard.hidden = false;
  el.statusCard.dataset.status = "failed";
  el.statusLabel.textContent = "Ошибка";
  el.statusBadge.textContent = "Ошибка";
  el.mediaTitle.textContent = "Не удалось выполнить запрос";
  el.mediaMeta.hidden = true;
  el.progress.removeAttribute("value");
  el.progressText.textContent = "";
  el.startedAt.textContent = "";
  el.statusDetail.textContent = message;
  el.downloadLink.hidden = true;
  el.episodeList.hidden = true;
  setBusy(false);
  state.running = false;
}

function stopPolling() {
  state.running = false;
  if (state.timer) {
    clearTimeout(state.timer);
    state.timer = null;
  }
  if (state.controller) {
    state.controller.abort();
    state.controller = null;
  }
  if (state.previewController) {
    state.previewController.abort();
    state.previewController = null;
  }
  state.generation += 1;
}

function schedulePoll(seconds) {
  if (!state.running) {
    return;
  }
  const delay = Math.max(
    1000,
    Math.min(30000, (Number(seconds) || POLL_FALLBACK_MS / 1000) * 1000),
  );
  state.timer = setTimeout(poll, delay);
}

async function parseJson(response) {
  try {
    return await response.json();
  } catch {
    return {};
  }
}

function parseEpisodes(params) {
  const numbers = (params.get("episodes") || "")
    .split(",")
    .map((value) => Number.parseInt(value, 10))
    .filter((value) => Number.isInteger(value) && value > 0);
  return numbers.length
    ? [...new Set(numbers)].sort((left, right) => left - right)
    : null;
}

function bodyFromParams(params, metadataOnly) {
  const audioOnly = params.get("audio_only") === "1";
  return {
    url: params.get("url") || "",
    audio_only: audioOnly,
    format: params.get("format") || undefined,
    quality: audioOnly ? null : (params.get("quality") || null),
    scope: params.get("scope") || "auto",
    episodes: parseEpisodes(params),
    metadata_only: metadataOnly,
    respond_json: false,
  };
}

function handleAuthError() {
  stopPolling();
  setBusy(false);
  showFormError("Нужен API-токен: откройте «Токен» и сохраните его.");
  setTokenPanel(true);
}

async function poll() {
  if (!state.running || !state.request) {
    return;
  }
  const controller = new AbortController();
  state.controller = controller;
  try {
    const response = await fetch("/videos", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify({
        url: state.request.url,
        audio_only: state.request.audioOnly,
        format: state.request.format,
        quality: state.request.audioOnly ? null : state.request.quality || null,
        scope: state.request.scope,
        episodes: state.request.episodes,
        respond_json: true,
      }),
      signal: controller.signal,
    });

    if (response.status === 401) {
      handleAuthError();
      return;
    }

    const data = await parseJson(response);
    state.errors = 0;
    if (response.status === 202) {
      renderStatus(data);
      setBusy(true);
      schedulePoll(data.retry_after);
      return;
    }

    if (
      response.status === 200 &&
      data.status === "ready" &&
      (data.download_url || Array.isArray(data.episodes))
    ) {
      renderReady(data);
      return;
    }

    const message = data.error || data.detail || `HTTP ${response.status}`;
    renderError(String(message));
  } catch (error) {
    if (error?.name === "AbortError") {
      return;
    }
    state.errors += 1;
    if (state.errors <= 5) {
      el.statusDetail.textContent = "Сеть недоступна, повторяем…";
      schedulePoll(3);
      return;
    }
    renderError("Не удалось связаться с сервером. Проверьте сеть и повторите.");
  } finally {
    if (state.controller === controller) {
      state.controller = null;
    }
  }
}

function startRequest(params) {
  stopPolling();
  showFormError("");
  const rawFormat = (params.get("format") || "").toLowerCase();
  const audioOnly = params.get("audio_only") === "1" ||
    isAudioFormat(rawFormat);
  const format = audioOnly
    ? (isAudioFormat(rawFormat) ? rawFormat : state.config.default_audio_format)
    : (state.config.video_formats.includes(rawFormat)
      ? rawFormat
      : state.config.default_video_format);
  const scope =
    ["auto", "episode", "season", "series"].includes(params.get("scope"))
      ? params.get("scope")
      : "auto";
  state.request = {
    url: params.get("url") || "",
    audioOnly,
    format,
    quality: audioOnly ? "" : (params.get("quality") || ""),
    scope,
    episodes: parseEpisodes(params),
  };
  state.running = true;
  state.errors = 0;
  setBusy(true);
  el.statusCard.hidden = false;
  el.statusCard.dataset.status = "queued";
  el.statusLabel.textContent = "Загрузка";
  el.statusBadge.textContent = "queued";
  el.mediaTitle.textContent = "Загрузка";
  el.mediaMeta.hidden = true;
  el.progress.removeAttribute("value");
  el.progressText.textContent = "Ожидание";
  el.startedAt.textContent = "";
  el.statusDetail.textContent = "Отправляем запрос…";
  el.downloadLink.hidden = true;
  el.episodeList.hidden = true;
  el.episodeList.replaceChildren();
  poll();
}

function validUrl(value) {
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function formatServerDetail(data, status) {
  if (typeof data.detail === "string") {
    return data.detail;
  }
  if (Array.isArray(data.detail)) {
    return data.detail.map((item) => item.msg || String(item)).join("; ");
  }
  return data.error || `HTTP ${status}`;
}

async function previewEpisodes(params) {
  stopPolling();
  const generation = state.generation;
  const controller = new AbortController();
  state.previewController = controller;
  hideSelection();
  state.preview = null;
  showFormError("");
  setBusy(true);
  el.statusCard.hidden = false;
  el.statusCard.dataset.status = "processing";
  el.statusLabel.textContent = "Проверка серий";
  el.statusBadge.textContent = "…";
  el.mediaTitle.textContent = "Ищем серии";
  el.mediaMeta.hidden = true;
  el.progress.removeAttribute("value");
  el.progressText.textContent = "";
  el.startedAt.textContent = "";
  el.statusDetail.textContent = "Определяем сезон и список серий…";
  el.downloadLink.hidden = true;
  el.episodeList.hidden = true;
  el.episodeList.replaceChildren();

  try {
    const response = await fetch("/videos", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
      },
      body: JSON.stringify(bodyFromParams(params, true)),
      signal: controller.signal,
    });
    const data = await parseJson(response);
    if (generation !== state.generation) {
      return;
    }
    if (response.status === 401) {
      handleAuthError();
      return;
    }
    if (response.status === 200 && Array.isArray(data.episodes)) {
      state.preview = { params, data };
      setBusy(false);
      el.statusCard.hidden = true;
      renderSelection();
      return;
    }
    if (response.status === 200 && (params.get("scope") || "") === "auto") {
      const next = new URLSearchParams(params.toString());
      next.set("scope", "episode");
      writeLocation(next);
      startRequest(next);
      return;
    }
    if (response.status === 422 && (params.get("scope") || "") === "auto") {
      const next = new URLSearchParams(params.toString());
      next.set("scope", "episode");
      writeLocation(next);
      startRequest(next);
      return;
    }
    setBusy(false);
    renderError(formatServerDetail(data, response.status));
  } catch (error) {
    if (error?.name === "AbortError" || generation !== state.generation) {
      return;
    }
    setBusy(false);
    renderError(
      "Не удалось проверить список серий. Проверьте сеть и повторите.",
    );
  } finally {
    if (state.previewController === controller) {
      state.previewController = null;
    }
  }
}

function startOrPreview(params) {
  const scope = params.get("scope") || "auto";
  if ((scope === "auto" || scope === "season") && !parseEpisodes(params)) {
    previewEpisodes(params);
    return;
  }
  startRequest(params);
}

function handleSubmit(event) {
  event.preventDefault();
  showFormError("");
  const url = el.url.value.trim();
  if (!validUrl(url)) {
    showFormError("Укажите корректную HTTP/HTTPS-ссылку.");
    return;
  }
  if (state.config.auth_required && !state.token) {
    showFormError("Сначала сохраните API-токен.");
    setTokenPanel(true);
    return;
  }
  const params = paramsFromForm();
  writeLocation(params);
  startOrPreview(params);
}

function resetView() {
  stopPolling();
  hideSelection();
  state.preview = null;
  setBusy(false);
  el.statusCard.hidden = true;
  el.downloadLink.hidden = true;
  el.episodeList.hidden = true;
  el.episodeList.replaceChildren();
  el.statusDetail.textContent = "";
  el.mediaTitle.textContent = "Загрузка";
  el.mediaMeta.hidden = true;
  showFormError("");
  el.url.value = "";
  history.pushState({}, "", "/ui");
  el.url.focus();
}

async function init() {
  const config = await loadConfig();
  fillConfig(config);
  updateTokenUi();
  if (state.token) {
    el.tokenInput.value = "";
  }
  const initialUrl = applyLocation();
  el.tokenToggle.addEventListener("click", () => {
    setTokenPanel(el.tokenPanel.hidden);
  });
  el.tokenSave.addEventListener("click", () => {
    const value = el.tokenInput.value.trim();
    if (!value) {
      showFormError("Введите токен.");
      return;
    }
    writeToken(value);
    el.tokenInput.value = "";
    setTokenPanel(false);
    showFormError("");
    const currentUrl = new URLSearchParams(location.search).get("url") || "";
    if (currentUrl && !state.running) {
      startOrPreview(new URLSearchParams(location.search));
    }
  });
  el.tokenClear.addEventListener("click", () => {
    writeToken("");
    setTokenPanel(true);
    showFormError("");
  });
  el.form.addEventListener("submit", handleSubmit);
  el.resetButton.addEventListener("click", resetView);
  el.selectionStart.addEventListener("click", startSelectedEpisodes);
  el.selectionAll.addEventListener("click", toggleAllEpisodes);
  el.selectionCancel.addEventListener("click", () => {
    hideSelection();
    state.preview = null;
    el.statusCard.hidden = true;
    setBusy(false);
  });
  el.modeVideo.addEventListener("change", syncMode);
  el.modeAudio.addEventListener("change", syncMode);
  addEventListener("popstate", () => {
    stopPolling();
    setBusy(false);
    const nextUrl = applyLocation();
    if (nextUrl) {
      startOrPreview(new URLSearchParams(location.search));
    } else {
      el.statusCard.hidden = true;
      el.downloadLink.hidden = true;
    }
  });
  if (initialUrl) {
    el.options.open = false;
    if (!state.config.auth_required || state.token) {
      startOrPreview(new URLSearchParams(location.search));
    } else {
      setTokenPanel(true);
      showFormError("Сохраните API-токен, чтобы начать загрузку.");
    }
  }
}

init();
