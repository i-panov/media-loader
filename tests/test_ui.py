from __future__ import annotations

from typing import Any, cast

import fakeredis.aioredis
import httpx
import pytest

from media_loader.api import create_app
from media_loader.config import Settings


class FakeArq:
    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> Any:
        del name, args, kwargs
        return object()


async def _ui_client(settings: Settings) -> tuple[Any, httpx.AsyncClient]:
    redis: Any = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app = create_app(
        settings=settings,
        redis_client=redis,
        arq_pool=cast(Any, FakeArq()),
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )
    return app, client


async def test_ui_static_and_config(settings: Settings) -> None:
    settings.auth_enabled = True
    app, client = await _ui_client(settings)
    async with app.router.lifespan_context(app):
        index = await client.get("/ui")
        assert index.status_code == 200
        assert 'id="download-form"' in index.text
        assert "/static/app.js" in index.text

        root = await client.get("/")
        assert root.status_code == 200

        script = await client.get("/static/app.js")
        assert script.status_code == 200
        styles = await client.get("/static/styles.css")
        assert styles.status_code == 200

        config = await client.get("/ui/config")
        assert config.status_code == 200
        payload = config.json()
        assert payload["auth_required"] is True
        assert "mp4" in payload["video_formats"]
        assert "mp3" in payload["audio_formats"]
        assert payload["quality_levels"]

        unauthorized = await client.post(
            "/videos",
            json={"url": "https://example.com/video"},
        )
        assert unauthorized.status_code == 401
    await client.aclose()


async def test_ui_config_when_auth_disabled(settings: Settings) -> None:
    app, client = await _ui_client(settings)
    async with app.router.lifespan_context(app):
        config = await client.get("/ui/config")
        assert config.status_code == 200
        assert config.json()["auth_required"] is False
    await client.aclose()


async def test_ui_index_missing_static(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from media_loader import api

    monkeypatch.setattr(api, "STATIC_DIR", settings.data_dir / "missing-static")
    app, client = await _ui_client(settings)
    async with app.router.lifespan_context(app):
        response = await client.get("/ui")
        assert response.status_code == 404
    await client.aclose()


def test_stale_preview_cannot_update_view_after_reset() -> None:
    import shutil
    import subprocess
    from pathlib import Path

    deno = shutil.which("deno")
    if deno is None:
        pytest.skip("deno is not installed")
    static_dir = Path("src/media_loader/static").resolve()
    app_uri = (static_dir / "app.js").as_uri()
    script = r"""
const elements = new Map();
function makeElement(id = "") {
  const listeners = {};
  const element = {
    id,
    value: "",
    checked: false,
    hidden: false,
    textContent: "",
    title: "",
    placeholder: "",
    disabled: false,
    children: [],
    dataset: {},
    className: "",
    tagName: "",
    addEventListener(type, handler) {
      (listeners[type] ||= []).push(handler);
    },
    async dispatch(type) {
      for (const handler of listeners[type] || []) {
        await handler({ preventDefault() {} });
      }
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = [...nodes];
    },
    setAttribute() {},
    removeAttribute() {},
    focus() {},
    querySelectorAll() {
      return this.children.filter((child) => child.tagName === "input");
    },
  };
  if (id === "#scope") element.value = "auto";
  if (id === "#mode-video") element.checked = true;
  if (id === "#video-format") element.value = "mp4";
  if (id === "#audio-format") element.value = "mp3";
  return element;
}
globalThis.document = {
  querySelector(selector) {
    if (!elements.has(selector)) elements.set(selector, makeElement(selector));
    return elements.get(selector);
  },
  createElement(tag) {
    const element = makeElement();
    element.tagName = tag;
    return element;
  },
};
globalThis.localStorage = {
  getItem() { return null; },
  setItem() {},
  removeItem() {},
};
globalThis.location = { search: "" };
globalThis.history = { pushState() {} };
globalThis.addEventListener = () => {};

const config = {
  auth_required: false,
  default_video_format: "mp4",
  default_audio_format: "mp3",
  quality_levels: ["360p", "720p"],
  video_formats: ["mp4", "mkv"],
  audio_formats: ["m4a", "mp3", "opus", "original"],
};
let markPreviewStarted;
let resolvePreview;
const previewStarted = new Promise((resolve) => { markPreviewStarted = resolve; });
globalThis.fetch = (url, options = {}) => {
  if (String(url) === "/ui/config") {
    return Promise.resolve(new Response(JSON.stringify(config), { status: 200 }));
  }
  if (String(url) === "/videos") {
    return new Promise((resolve, reject) => {
      markPreviewStarted();
      options.signal?.addEventListener("abort", () => {
        reject(new DOMException("aborted", "AbortError"));
      }, { once: true });
      resolvePreview = (data) => resolve(
        new Response(JSON.stringify(data), { status: 200 }),
      );
    });
  }
  throw new Error(`unexpected fetch: ${url}`);
};

await import(APP_URI);
await new Promise((resolve) => setTimeout(resolve, 20));
elements.get("#url").value = "https://example.com/series";
await elements.get("#download-form").dispatch("submit");
await previewStarted;
await elements.get("#reset-button").dispatch("click");
resolvePreview({
  status: "ok",
  metadata_only: true,
  collection: true,
  scope: "season",
  series: { id: "old", title: "Old series" },
  season: 1,
  seasons: [1],
  episodes: [{ season: 1, episode: 1, title: "Old episode" }],
  episodes_total: 1,
});
await new Promise((resolve) => setTimeout(resolve, 20));
if (!elements.get("#selection-card").hidden || !elements.get("#status-card").hidden) {
  throw new Error("stale preview changed the view after reset");
}
""".replace("APP_URI", repr(app_uri))
    result = subprocess.run(
        [deno, "eval", f"--allow-read={static_dir}", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
