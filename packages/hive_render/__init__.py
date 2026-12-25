"""Render lane: turn a clip's OTIO into a captioned, loudness-normalised 1080x1920 mp4 + jpg thumbnail."""
from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import time
from pathlib import Path

from hive_core import OUT, config

__all__ = ["render"]


def _swap(new, old) -> None:
    """Windows will not replace a file that a player has open: give it a moment, then say so."""
    for left in range(20, -1, -1):
        try:
            return os.replace(new, old)
        except PermissionError:
            if not left:
                raise RuntimeError(f"{old.name} is open in another program; close it there and render again") from None
            time.sleep(0.5)


def render(con, clip_id: str, lane: str = "fast", style: str = "fast", otio=None, say=lambda _msg: None, also: dict | None = None) -> dict:
    """Renders OUT/<asset_id>/<clip_id>.mp4 (+ .jpg), sets render_path/render_lane/render_style/status='rendered', returns the updated clips row.
    style: a name from config/styles.yaml, `fast`/`studio` (that lane, plain), or "" = routed by marker tag, then channel.
    otio: an edited timeline for this clip. It replaces the clip's own only when the render has succeeded.
    also: more columns of the clip (its new range), written together with the new path. File, timeline and row change together or not at all."""
    if lane not in ("fast", "studio"):
        raise ValueError(f"lane must be 'fast' or 'studio', got {lane!r}")
    from hive_distribute import review
    clip = con.execute("select c.asset_id, c.otio_path, c.status, c.tags, a.channel from clips c join media_assets a using (asset_id) where clip_id = %s", (clip_id,)).fetchone()
    if not clip:
        raise KeyError(f"unknown clip {clip_id}")
    if why := review.locked(con, clip_id):
        raise ValueError(f"clip {clip_id} {why}; re-rendering would change what was approved")
    if not clip["otio_path"]:
        raise ValueError(f"clip {clip_id} has no otio_path; run hive_cut first")
    from hive_render import fast, studio, styles
    if lane == "studio" and style in ("", "fast"):
        style = "studio"
    style = style or styles.route(clip["tags"] or [], config("channels")["channels"].get(clip["channel"]) or {})
    known = config("styles")["styles"]
    if style not in known and style not in styles.LANES:
        raise ValueError(f"unknown style {style!r}; use one of {[*known, *styles.LANES]}")
    if style in known and lane == "studio":
        raise ValueError("styles are built on the fast lane; leave lane empty")
    lane = "studio" if style == "studio" else "fast"
    out = OUT / clip["asset_id"] / f"{clip_id}.mp4"
    new, thumb = out.with_name(f"{clip_id}.new.mp4"), out.with_name(f"{clip_id}.new.jpg")
    timeline = otio or clip["otio_path"]
    try:
        if style in known:
            styles.render(timeline, new, config("render_presets"), style, clip["channel"], say)
        elif lane == "studio":
            studio.render(timeline, new, config("render_presets"))
        else:
            fast.render(timeline, new, config("render_presets"), say)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "1", "-i", str(new), "-frames:v", "1",
                        "-vf", "scale=540:-2", "-q:v", "3", str(thumb)], check=True)
        if why := review.locked(con, clip_id):          # a person approved the old version while we were drawing
            raise ValueError(f"clip {clip_id} {why}; the new version was thrown away")
        kept = []
        try:
            for fresh, old in [(new, out), *([(Path(otio), Path(clip["otio_path"]))] if otio else [])]:
                if old.exists():
                    _swap(old, bak := old.with_name(old.name + ".old"))
                    kept.append((bak, old))
                _swap(fresh, old)
            cols = {"render_path": str(out), "render_lane": lane, "render_style": style, **(also or {})}
            row = con.execute(f"update clips set {', '.join(f'{k} = %s' for k in cols)}, status = case when status = 'pending' then status else 'rendered' end where clip_id = %s returning *",
                              (*cols.values(), clip_id)).fetchone()
        except BaseException:
            for bak, old in kept:
                _swap(bak, old)
            raise
        for bak, _ in kept:
            with contextlib.suppress(OSError):
                bak.unlink(missing_ok=True)
        try:
            _swap(thumb, out.with_suffix(".jpg"))
        except (OSError, RuntimeError) as ex:            # only the small picture in the note
            logging.getLogger(__name__).warning("%s: old thumbnail kept: %s", clip_id, ex)
    finally:
        new.unlink(missing_ok=True)
        thumb.unlink(missing_ok=True)
    try:
        review.changed(clip_id, out)
    except OSError as ex:        # the note keeps its old version stamp, so distribute() will refuse it
        logging.getLogger(__name__).warning("%s: could not update its review note: %s", clip_id, ex)
    return row
