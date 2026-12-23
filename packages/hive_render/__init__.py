"""Render lane: turn a clip's OTIO into a captioned, loudness-normalised 1080x1920 mp4 + jpg thumbnail."""
from __future__ import annotations

import subprocess

from hive_core import OUT, config

__all__ = ["render"]


def render(con, clip_id: str, lane: str = "fast", style: str = "fast") -> dict:
    """Renders OUT/<asset_id>/<clip_id>.mp4 (+ .jpg), sets render_path/render_lane/render_style/status='rendered', returns the updated clips row.
    style: a name from config/styles.yaml, `fast`/`studio` (that lane, plain), or "" = routed by marker tag, then channel."""
    if lane not in ("fast", "studio"):
        raise ValueError(f"lane must be 'fast' or 'studio', got {lane!r}")
    clip = con.execute("select c.asset_id, c.otio_path, c.status, c.tags, a.channel from clips c join media_assets a using (asset_id) where clip_id = %s", (clip_id,)).fetchone()
    if not clip:
        raise KeyError(f"unknown clip {clip_id}")
    if clip["status"] in ("approved", "scheduled"):
        raise ValueError(f"clip {clip_id} is already {clip['status']}; re-rendering would change what was approved")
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
    if style in known:
        styles.render(clip["otio_path"], out, config("render_presets"), style, clip["channel"])
    else:
        (fast if lane == "fast" else studio).render(clip["otio_path"], out, config("render_presets"))
    thumb = out.with_suffix(".jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "1", "-i", str(out), "-frames:v", "1",
                    "-vf", "scale=540:-2", "-q:v", "3", str(thumb)], check=True)
    return con.execute("update clips set render_path = %s, render_lane = %s, render_style = %s, status = 'rendered' where clip_id = %s returning *",
                       (str(out), lane, style, clip_id)).fetchone()
