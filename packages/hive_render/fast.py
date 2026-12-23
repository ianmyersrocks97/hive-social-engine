"""Fast lane: one ffmpeg pass (accurate seek, dynamic 9:16 crop, burned captions, NVENC) after a loudnorm measuring pass."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

from hive_render import captions

JUMP = 0.12      # normalised x move between two keyframes that counts as a hard cut (pans are slower than this per 250 ms)
TOL_PX = 2.0     # simplification tolerance


def probe(path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration,size",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), {})
    return {"w": v.get("width"), "h": v.get("height"), "audio": any(s["codec_type"] == "audio" for s in j["streams"]),
            "dur_ms": round(float(j["format"].get("duration", 0)) * 1000), "size": int(j["format"].get("size", 0))}


def _rdp(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    (t0, x0), (t1, x1) = pts[0], pts[-1]
    worst, k = 0.0, 0
    for i in range(1, len(pts) - 1):
        err = abs(pts[i][1] - (x0 + (x1 - x0) * (pts[i][0] - t0) / ((t1 - t0) or 1)))
        if err > worst:
            worst, k = err, i
    return [pts[0], pts[-1]] if worst <= TOL_PX else _rdp(pts[:k + 1])[:-1] + _rdp(pts[k:])


def shots(reframe: list[dict]) -> list[list[tuple[int, float]]]:
    """Keyframes (t ms, centre x 0..1) split into shots wherever x jumps more than JUMP (a hard cut)."""
    kf: dict[int, float] = {}
    for k in sorted(reframe, key=lambda k: k["t"]):
        kf[max(0, int(k["t"]))] = float(k["x"])
    runs: list[list[tuple[int, float]]] = []
    for t, cx in sorted(kf.items()) or [(0, 0.5)]:
        if runs and abs(cx - runs[-1][-1][1]) <= JUMP * max(1, (t - runs[-1][-1][0]) / 250):   # a pan can't cover JUMP in 250 ms
            runs[-1].append((t, cx))
        else:
            runs.append([(t, cx)])
    return runs


def crop_x_expr(reframe: list[dict], src_w: int, crop_w: int) -> str:
    """Piecewise-linear crop x (pixels) as a sum of gated segments over `t` (no nesting, so 60 s stays a few KB)."""
    px = lambda cx: round(min(max(cx * src_w - crop_w / 2, 0), src_w - crop_w), 1)
    runs = [[(t / 1000, px(cx), cx) for t, cx in run] for run in shots(reframe)]
    pieces = [(0.0, runs[0][0][0], runs[0][0][1], runs[0][0][1])]
    for i, run in enumerate(runs):
        line = _rdp([(t, x) for t, x, _ in run])
        pieces += [(a[0], b[0], a[1], b[1]) for a, b in zip(line, line[1:])]
        end_t, end_x = line[-1]
        nxt = runs[i + 1][0][0] if i + 1 < len(runs) else 1e6        # hard jump: hold, then step at the new shot's first keyframe
        pieces.append((end_t, nxt, end_x, end_x))
    terms = []
    for a, b, x0, x1 in pieces:
        if b <= a:
            continue
        body = f"{x0}" if x0 == x1 else f"({x0}+({x1 - x0:.1f})*(t-{a:.3f})/{b - a:.3f})"
        terms.append(f"gte(t,{a:.3f})*lt(t,{b:.3f})*{body}")
    return "+".join(terms)


def _run(args: list[str], cwd: str) -> str:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-y", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"ffmpeg failed ({r.returncode}): {r.stderr[-1500:]}")
    return r.stderr


def encode(in_args: list[str], vf: str, words: list[dict], preset: dict, out_path, dur_ms: int) -> Path:
    """Shared by the fast and studio lanes: `in_args` = input options + `-i`, `vf` = leading video filters ('' = none).
    Measures loudness, then one NVENC pass with scale, captions and linear loudnorm. Verified, then atomically moved to out_path."""
    f = preset["fast"]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(out_path.stem + ".part.mp4")
    ln = f"loudnorm=I={f['loudness_lufs']}:TP={f['true_peak_db']}:LRA=11"
    with tempfile.TemporaryDirectory(prefix="hive_fast_") as d:
        Path(d, "c.ass").write_text(captions.ass(words, preset), "utf-8")
        chain = ([vf] if vf else []) + [f"scale={f['width']}:{f['height']}:flags=lanczos", f"fps={f['fps']}", "ass=c.ass", "format=yuv420p"]
        Path(d, "vf.txt").write_text(",".join(chain), "utf-8")
        log = _run([*in_args, "-t", f"{dur_ms / 1000:.3f}", "-map", "0:a:0", "-af", ln + ":print_format=json", "-f", "null", "-"], d)
        m = json.loads(re.findall(r"\{[^{}]*\}", log)[-1])
        af = "aresample=48000"
        if math.isfinite(float(m["input_i"])):
            af = (f"{ln}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
                  f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,aresample=48000")
        _run([*in_args, "-t", f"{dur_ms / 1000:.3f}", "-map", "0:v:0", "-map", "0:a:0?", "-dn", "-/filter:v", "vf.txt", "-af", af,
              "-c:v", f["codec"], "-preset", f["preset"], "-rc", "vbr", "-cq", str(f["cq"]), "-b:v", "0", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", f["audio_bitrate"], "-ar", "48000", "-movflags", "+faststart", str(tmp_out)], d)
    p = probe(tmp_out)
    if not p["size"] or not p["audio"] or abs(p["dur_ms"] - dur_ms) > 150:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"render verification failed: {p}, wanted {dur_ms} ms with audio")
    os.replace(tmp_out, out_path)
    return out_path


def render(otio_path, out_path, preset: dict, words: list[dict] | None = None) -> Path:
    """`words` overrides the clip's own caption words; [] = no captions (the styles draw their own)."""
    from hive_cut import timeline
    tl = timeline.read_otio(otio_path)
    src, (start, end) = tl["asset"]["local_path"], tl["source_range_ms"]
    p = probe(src)
    crop_w = int(p["h"] * 9 / 16) // 2 * 2
    vf = f"crop=w={crop_w}:h={p['h']}:y=0:x='{crop_x_expr(tl['reframe'], p['w'], crop_w)}'"
    return encode(["-ss", f"{start / 1000:.3f}", "-i", str(src)], vf, tl["words"] if words is None else words, preset, out_path, end - start)
