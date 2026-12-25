"""The trim page: open a clip, drag its start and end, save. Served by the marker server on 127.0.0.1:8797 (see hive_ingest.marker_app,
which refuses foreign hosts and origins). The page only ever names a clip id; every path comes from the database."""
from __future__ import annotations

import json
import re
import tempfile
import threading
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

import hive_core
from hive_core import WORK, connect, gpu

ID = re.compile(r"[0-9a-z]{1,64}-\d{1,12}-\d{1,12}")
SHORTEST, LONGEST = 3000, 180_000          # ms; 3 minutes is the limit for Shorts
PAD = (30_000, 120_000, 600_000)           # how much of the recording around the clip the page can show
HEADERS = {"Content-Security-Policy": "default-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
router = APIRouter()
jobs: dict[str, dict] = {}                 # clip id -> {"state": working|done|failed, "step", "error"}
_jobs, _proxy = threading.Lock(), threading.Lock()


class Refused(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status = status


def _clip(con, clip_id: str) -> dict:
    row = con.execute("select c.*, a.local_path, a.duration_ms, a.channel from clips c join media_assets a using (asset_id) where clip_id = %s",
                      (clip_id,)).fetchone() if ID.fullmatch(clip_id) else None
    if not row:
        raise Refused(404, "There is no clip with that name.")
    return row


def _why_not(con, clip: dict) -> str | None:
    from hive_distribute import review
    if why := review.locked(con, clip["clip_id"]):
        return f"This clip {why}, so it can no longer be changed."
    if not clip["otio_path"] or not Path(clip["otio_path"]).exists():
        return "This clip has no cut list on this PC."
    if not clip["local_path"] or not Path(clip["local_path"]).exists():
        return "The recording this clip comes from is no longer on this PC."
    return None


# ---------------------------------------------------------------- the edit itself
def _check(start: int, end: int, duration: int) -> None:
    if not 0 <= start < end <= duration:
        raise Refused(400, f"The clip must lie inside the recording (0 to {duration / 1000:.1f} s).")
    if not SHORTEST <= end - start <= LONGEST:
        raise Refused(400, f"A clip must be {SHORTEST // 1000} to {LONGEST // 1000} seconds long; this is {(end - start) / 1000:.1f} s.")


def x_at(reframe: list[dict], t: float) -> float:
    """Crop centre at t, the way the renderer moves it: a slide between keyframes, a hold before a hard jump."""
    from hive_render import fast
    for run in reversed(fast.shots(reframe)):
        if t >= run[0][0]:
            for (t0, x0), (t1, x1) in zip(run, run[1:]):
                if t < t1:
                    return x0 + (x1 - x0) * (t - t0) / (t1 - t0)
            return run[-1][1]
    return fast.shots(reframe)[0][0][1]


def trim(otio_path, out_path, start: int, end: int, asset: dict) -> dict:
    """Write the clip's timeline with a new range. What was inside it stays exactly as it was (also corrected caption words and the crop);
    only ground that is new gets words from the transcript and a fresh crop."""
    from hive_cut import timeline, visual
    _check(start, end, asset["duration_ms"])
    tl = timeline.read_otio(otio_path)
    a, b = int(tl["clip"]["start_ms"]), int(tl["clip"]["end_ms"])
    work = WORK / "work" / asset["asset_id"]
    cached = lambda name: json.loads((work / f"{name}.json").read_text("utf-8")) if (work / f"{name}.json").exists() else None      # noqa: E731
    said = (cached("transcript") or {}).get("words", [])
    words = [w for w in said if w["s"] < a] + [{**w, "s": w["s"] + a, "e": w["e"] + a} for w in tl["words"]] + [w for w in said if w["s"] >= b]
    words = [{**w, "s": w["s"] - start, "e": w["e"] - start} for w in words if start <= w["s"] < end]
    crop = [{**k, "t": k["t"] + a} for k in tl["reframe"]] or [{"t": a, "x": 0.5}]
    lo, hi = max(a, start), min(b, end)
    if lo >= hi:
        raise Refused(400, "The new range must share at least some of the clip.")
    keep = [{"t": lo, "x": x_at(crop, lo)}, *(k for k in crop if lo < k["t"] < hi), {"t": hi - 1, "x": x_at(crop, hi - 1)}]
    fresh = lambda x, y: [{**k, "t": k["t"] + x} for k in visual.reframe(tl["asset"]["local_path"], x, y, cached("scenes") or [])]        # noqa: E731
    tl["asset"]["local_path"] = asset["local_path"]
    crop = (fresh(start, a) if start < a else []) + keep + (fresh(b, end) if end > b else [])
    clip = {**tl["clip"], "start_ms": start, "end_ms": end, "hook_text": " ".join(w["w"].strip() for w in words if w["s"] < max(5000, words[0]["s"] + 2000))}
    timeline.write_otio(clip, tl["asset"], [{**k, "t": k["t"] - start} for k in crop], words, out_path)
    return {"start_ms": start, "end_ms": end, "hook_text": clip["hook_text"], "transcript": " ".join(w["w"].strip() for w in words)}


def save(con, clip_id: str, start: int, end: int, say=lambda _msg: None) -> dict:
    """Trim and render in the clip's current look. The clip keeps its old cut, file and row until the new file is finished."""
    import hive_render
    clip = _clip(con, clip_id)
    if why := _why_not(con, clip):
        raise Refused(409, why)
    new = Path(clip["otio_path"]).with_suffix(".edit.otio")
    look = clip["render_style"] or clip["render_lane"] or ""        # no style on record = rendered plain, before looks existed
    try:
        row = trim(clip["otio_path"], new, start, end, clip)
        hive_render.render(con, clip_id, style=look, otio=new, say=say)
    finally:
        new.unlink(missing_ok=True)
    return con.execute("update clips set start_ms = %s, end_ms = %s, hook_text = %s, transcript = %s where clip_id = %s returning *",
                       (row["start_ms"], row["end_ms"], row["hook_text"], row["transcript"], clip_id)).fetchone()


def _work(clip_id: str, start: int, end: int) -> None:
    job = jobs[clip_id]
    try:
        with connect() as con:
            job["step"] = "Waiting for its turn"
            with gpu(con):
                save(con, clip_id, start, end, lambda s: job.update(step=s))
        job.update(state="done", step="")
    except Exception as ex:
        job.update(state="failed", error=str(ex)[:600] or type(ex).__name__)


# ---------------------------------------------------------------- web
def _json(fn):
    try:
        return JSONResponse(fn(), headers=HEADERS)
    except Refused as ex:
        return JSONResponse({"error": str(ex)}, ex.status, headers=HEADERS)
    except Exception as ex:
        return JSONResponse({"error": f"{type(ex).__name__}: {ex}"[:300]}, 500, headers=HEADERS)


def _range(clip: dict, pad: int) -> tuple[int, int]:
    pad = next((p for p in PAD if p >= pad), PAD[-1])
    lo, hi, step = clip["start_ms"] - pad, clip["end_ms"] + pad, PAD[0]          # on a 30 s grid, so a small trim shows the same copy again
    return max(lo // step * step, 0), min(-(-hi // step) * step, clip["duration_ms"])


@router.get("/edit")
@router.get("/edit/{clip_id}")
def page(clip_id: str = ""):
    return FileResponse(Path(__file__).with_name("trim.html"), media_type="text/html", headers=HEADERS)


@router.get("/edit/{clip_id}/data")
def data(clip_id: str, pad: int = PAD[0]):
    def run():
        with connect() as con:
            if clip_id == "all":
                return [{"id": r["clip_id"], "title": r["title"], "s": (r["end_ms"] - r["start_ms"]) / 1000, "status": r["status"]} for r in con.execute(
                    "select clip_id, title, start_ms, end_ms, status from clips where render_path is not null order by created_at desc limit 50").fetchall()]
            clip = _clip(con, clip_id)
            lo, hi = _range(clip, pad)
            f = WORK / "work" / clip["asset_id"] / "transcript.json"
            a, b, words, crop = clip["start_ms"], clip["end_ms"], [], []
            if clip["otio_path"] and Path(clip["otio_path"]).exists():
                from hive_cut import timeline
                tl = timeline.read_otio(clip["otio_path"])
                words = [{**w, "s": w["s"] + a, "e": w["e"] + a} for w in tl["words"]]
                crop = [[k["t"] + a, k["x"]] for k in tl["reframe"]]
            said = json.loads(f.read_text("utf-8"))["words"] if f.exists() else []
            words = [w for w in said if lo <= w["s"] < a] + words + [w for w in said if b <= w["s"] < hi]
            return {"title": clip["title"], "look": (clip["render_style"] or clip["render_lane"] or "fast").replace("_", " "), "start": a, "end": b, "lo": lo, "hi": hi, "duration": clip["duration_ms"],
                    "words": [[w["s"], w["e"], w["w"].strip()] for w in words], "crop": crop, "locked": _why_not(con, clip), "shortest": SHORTEST, "longest": LONGEST,
                    "rendered": bool(clip["render_path"] and Path(clip["render_path"]).exists()), "job": jobs.get(clip_id)}
    return _json(run)


@router.get("/edit/{clip_id}/job")
def job(clip_id: str):
    return _json(lambda: jobs.get(clip_id) or {})


@router.get("/edit/{clip_id}/recording.mp4")
def recording(clip_id: str, lo: int, hi: int):
    """A small, quick-to-seek copy of the recording around the clip. Phones cannot play an .mkv."""
    from hive_render import beats, fast
    try:
        with connect() as con:
            clip = _clip(con, clip_id)
        if (lo, hi) not in [_range(clip, p) for p in PAD]:
            raise Refused(400, "That part of the recording is not on offer.")
        if not clip["local_path"] or not Path(clip["local_path"]).exists():
            raise Refused(404, "The recording this clip comes from is no longer on this PC.")
        beats.CACHE.mkdir(parents=True, exist_ok=True)
        with _proxy, tempfile.TemporaryDirectory(prefix="tmp_", dir=beats.CACHE) as d:
            c = {"dir": Path(d), "used": set()}
            made = beats.cached(c, "preview", [beats.file_id(clip["local_path"]), lo, hi], "mp4", lambda out: fast._run(
                ["-hwaccel", "auto", "-ss", f"{lo / 1000:.3f}", "-t", f"{(hi - lo) / 1000:.3f}", "-i", str(clip["local_path"]), "-map", "0:v:0", "-map", "0:a:0?", "-vf", "fps=30,scale=-2:480,format=yuv420p",
                 "-c:v", "h264_nvenc", "-preset", "p3", "-cq", "30", "-g", "15", "-bf", "0", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out)], d))
            beats.prune(c["used"])
        return FileResponse(made, media_type="video/mp4")
    except Refused as ex:
        return JSONResponse({"error": str(ex)}, ex.status, headers=HEADERS)


@router.get("/edit/{clip_id}/clip.mp4")
def finished(clip_id: str):
    try:
        with connect() as con:
            path = _clip(con, clip_id)["render_path"]
        if not path or not Path(path).exists():
            raise Refused(404, "This clip has not been rendered yet.")
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})
    except Refused as ex:
        return JSONResponse({"error": str(ex)}, ex.status, headers=HEADERS)


@router.post("/edit/{clip_id}")
async def store(clip_id: str, request: Request):
    from anyio import to_thread
    try:
        body = json.loads(await request.body())
        start, end = body["start_ms"], body["end_ms"]
        if type(start) is not int or type(end) is not int:
            raise TypeError
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"error": "Send start_ms and end_ms as whole milliseconds."}, 400, headers=HEADERS)

    def run():
        with connect() as con:
            clip = _clip(con, clip_id)
            if why := _why_not(con, clip):
                raise Refused(409, why)
        _check(start, end, clip["duration_ms"])
        with _jobs:
            if (jobs.get(clip_id) or {}).get("state") == "working":
                raise Refused(409, "This clip is being rendered right now.")
            jobs[clip_id] = {"state": "working", "step": "Starting", "error": ""}
        threading.Thread(target=_work, args=(clip_id, start, end), daemon=True).start()
        return jobs[clip_id]
    return await to_thread.run_sync(lambda: _json(run))
