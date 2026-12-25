"""Ingest: staging watcher, OBS marker listener, Touch Portal marker endpoint."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

from hive_core import STAGING, config

from . import archive  # noqa: F401  (hive_ingest.archive.archive / .evict)

log = logging.getLogger("hive_ingest")
VIDEO_EXT = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi"}
TAG_RE = re.compile(r"[A-Za-z0-9_:\- ]{1,64}")
LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}


def probe_ms(path) -> int | None:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=60).stdout
        return round(float(json.loads(out)["format"]["duration"]) * 1000) or None
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        return None


def _stable(path, settle: float, timeout: float) -> int:
    """Wait until size+mtime stop changing for `settle` seconds and ffprobe reads a duration; return it in ms."""
    end, last, since = time.monotonic() + timeout, None, time.monotonic()
    while time.monotonic() < end:
        try:
            st = os.stat(path)
        except OSError:
            st = None
        sig = st and (st.st_size, st.st_mtime_ns)
        if sig != last:
            last, since = sig, time.monotonic()
        elif sig and time.monotonic() - since >= settle and (ms := probe_ms(path)):
            return ms
        time.sleep(max(0.05, min(0.25, settle / 4)))
    raise TimeoutError(f"{path} never became stable and readable")


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def resolve_channel(path, channel=None) -> str:
    cfg = config("channels")
    if channel:
        if channel not in cfg["channels"]:
            raise ValueError(f"unknown channel {channel!r}; use one of {sorted(cfg['channels'])}")
        return channel
    name = Path(path).name.lower()
    hits = [k for k in cfg["channels"] if name.startswith(k.lower())]
    if hits:
        return max(hits, key=len)
    try:
        rel = Path(path).resolve().relative_to(Path(STAGING).resolve())
        if len(rel.parts) > 1 and rel.parts[0].lower() in cfg["channels"]:
            return rel.parts[0].lower()
    except ValueError:
        pass
    return cfg["default"]


def _markers(path) -> list[dict]:
    side = Path(path).with_suffix(".marker.json")
    try:
        raw = json.loads(side.read_text("utf-8"))["markers"]
        return [{"t_ms": int(m["t_ms"]), "tag": str(m["tag"])} for m in raw]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def ingest_file(con, path, channel=None, settle: float = 2.0, timeout: float = 600) -> dict:
    path = str(Path(path).resolve())
    duration = _stable(path, settle, timeout)
    sha = _sha256(path)
    row = con.execute("select * from media_assets where sha256=%s", (sha,)).fetchone()
    if row:
        if not row["local_path"] or not os.path.exists(row["local_path"]):
            row = con.execute("update media_assets set local_path=%s where asset_id=%s returning *",
                              (path, row["asset_id"])).fetchone()
        return row
    con.execute("insert into media_assets (asset_id, sha256, channel, source_name, duration_ms, local_path, markers) "
                "values (%s,%s,%s,%s,%s,%s,%s) on conflict (sha256) do nothing",
                (sha[:16], sha, resolve_channel(path, channel), Path(path).name, duration, path,
                 json.dumps(_markers(path))))
    return con.execute("select * from media_assets where sha256=%s", (sha,)).fetchone()


def watch(con, on_asset, stop: threading.Event | None = None, **kw) -> None:
    """Ingest everything in STAGING now and whatever lands later. Blocks until `stop` is set / Ctrl-C."""
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
    stop, q, seen = stop or threading.Event(), queue.Queue(), set()

    def want(p):
        p = str(p)
        if Path(p).suffix.lower() in VIDEO_EXT and p not in seen:
            seen.add(p)
            q.put(p)

    class H(FileSystemEventHandler):
        def on_created(self, e):
            not e.is_directory and want(e.src_path)

        on_modified = on_created

        def on_moved(self, e):
            not e.is_directory and want(e.dest_path)

    STAGING.mkdir(parents=True, exist_ok=True)
    obs = Observer()
    obs.schedule(H(), str(STAGING), recursive=True)
    obs.start()
    try:
        for p in STAGING.rglob("*"):
            if p.is_file():
                want(p)
        while not stop.is_set():
            try:
                p = q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                on_asset(ingest_file(con, p, **kw))
            except Exception:  # one bad file must not kill the loop
                log.exception("ingest failed for %s", p)
            finally:
                seen.discard(p)   # a later change (file replaced) may re-queue it; ingest is idempotent
    finally:
        obs.stop()
        obs.join(5)


def _obs_password(cfg_path=None) -> str:
    p = Path(cfg_path or os.path.expandvars("%APPDATA%/obs-studio/plugin_config/obs-websocket/config.json"))
    return json.loads(p.read_text("utf-8")).get("server_password", "")


class NotRecording(RuntimeError):
    pass


class ObsMarkers:
    """Read-only OBS websocket listener. Never starts, stops or alters anything in OBS."""

    def __init__(self, on_recording=None, host="localhost", port=4455, config_path=None):
        self.on_recording, self.host, self.port, self.config_path = on_recording, host, port, config_path
        self.recording, self.markers, self.t0 = False, [], 0.0
        self._lock = threading.Lock()
        self._req = self._events = None

    def start(self) -> "ObsMarkers":
        import obsws_python as obsws
        kw = dict(host=self.host, port=self.port, password=_obs_password(self.config_path), timeout=5)
        self._req, self._events = obsws.ReqClient(**kw), obsws.EventClient(**kw)
        self._events.callback.register([self.on_record_state_changed, self.on_stream_state_changed])
        st = self._req.get_record_status()   # already recording when we attach: pick the clock up mid-way
        same = self.recording and self.markers and st.output_duration >= self.markers[-1]["t_ms"]
        if st.output_active and not same:   # a reconnect inside the same recording keeps its markers
            if self.recording and self.markers:
                log.warning("a new recording started while disconnected from OBS; %d markers of the old one lost, "
                            "drop that file into staging to process it", len(self.markers))
            self._begin(st.output_duration / 1000)
        elif self.recording and not st.output_active:
            self.recording = False
            log.warning("recording ended while disconnected from OBS; %d markers lost", len(self.markers))
        return self

    def run(self, every: float = 10.0) -> None:
        """Stay attached for ever: OBS may start late, restart, or have its websocket switched off."""
        said = None
        while True:
            try:
                if self._req is None:
                    self.start()
                    log.info("attached to OBS")
                    said = None
                else:
                    self._req.get_version()
            except Exception as ex:
                if said != type(ex).__name__:
                    said = type(ex).__name__
                    log.warning("OBS not reachable (%s); retrying every %ss", said, every)
                try:
                    self.stop()
                except Exception:
                    pass
                self._req = self._events = None
            time.sleep(every)

    def stop(self) -> None:
        for c in (self._events, self._req):
            if c:
                c.disconnect()

    def _begin(self, elapsed=0.0):
        with self._lock:
            self.recording, self.markers, self.t0 = True, [], time.monotonic() - elapsed

    def _now_ms(self) -> int:
        try:
            return int(self._req.get_record_status().output_duration)   # pause-safe
        except Exception:
            return round((time.monotonic() - self.t0) * 1000)

    def marker(self, tag: str) -> dict:
        if not self.recording:
            raise NotRecording("OBS is not recording")
        m = {"t_ms": self._now_ms(), "tag": tag}
        with self._lock:
            self.markers.append(m)
        return m

    def on_record_state_changed(self, data) -> None:
        if data.output_state == "OBS_WEBSOCKET_OUTPUT_STARTED":
            self._begin()
        elif data.output_state == "OBS_WEBSOCKET_OUTPUT_STOPPED":
            with self._lock:
                was, self.recording, marks = self.recording, False, list(self.markers)
            path = getattr(data, "output_path", None)
            if not (was and path):
                return
            side = Path(path).with_suffix(".marker.json")
            tmp = side.with_name(side.name + ".tmp")
            tmp.write_text(json.dumps({"markers": marks}), "utf-8")
            os.replace(tmp, side)
            if self.on_recording:
                self.on_recording(path)

    def on_stream_state_changed(self, data) -> None:
        tag = {"OBS_WEBSOCKET_OUTPUT_STARTED": "stream:start", "OBS_WEBSOCKET_OUTPUT_STOPPED": "stream:stop"}.get(
            data.output_state)
        if tag and self.recording:
            self.marker(tag)


def _host_only(header: str) -> str:
    return header[:header.index("]") + 1] if header.startswith("[") else header.split(":")[0]


def _allowed(request) -> bool:
    """Loopback only: a foreign Host is DNS rebinding. Markers are for Touch Portal, so anything from a browser is refused.
    The trim page is a browser page: it may only be opened directly and only talk to itself."""
    h, host = request.headers, request.headers.get("host", "")
    if _host_only(host) not in LOOPBACK:
        return False
    if not (request.url.path + "/").startswith("/edit/"):
        return "origin" not in h and "sec-fetch-site" not in h          # <img src> from a web page sends no Origin
    if h.get("sec-fetch-site", "none") not in ("none", "same-origin") or h.get("origin", f"http://{host}") != f"http://{host}":
        return False
    return request.method in ("GET", "HEAD") or "origin" in h


def marker_app(obs):
    """The engine's local web server: Touch Portal markers and the trim page."""
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def loopback_only(request, call_next):
        if not _allowed(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return await call_next(request)

    @app.api_route("/marker/{tag}", methods=["GET", "POST"])
    def add_marker(tag: str):
        if not TAG_RE.fullmatch(tag):
            return JSONResponse({"error": "bad tag"}, status_code=400)
        try:
            return obs.marker(tag)
        except NotRecording:
            return JSONResponse({"error": "not recording"}, status_code=409)

    import hive_edit
    app.include_router(hive_edit.router)
    return app


def serve_markers(obs) -> None:
    import uvicorn
    uvicorn.run(marker_app(obs), host="127.0.0.1", port=8797, log_level="warning")
