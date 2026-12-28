"""Fast lane (dynamic 9:16 crop, burned captions, NVENC; drawn beat by beat in beats.py)"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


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
        kf[max(0, k["t"])] = float(k["x"])
    runs: list[list[tuple[int, float]]] = []
    for t, cx in sorted(kf.items()) or [(0, 0.5)]:
        if runs and abs(cx - runs[-1][-1][1]) <= JUMP * max(1, (t - runs[-1][-1][0]) / 250):   # a pan can't cover JUMP in 250 ms
            runs[-1].append((t, cx))
        else:
            runs.append([(t, cx)])
    return runs


def add(terms: list[str]) -> str:
    """A long sum in brackets of 40: ffmpeg gives up ("Cannot allocate memory") on about 100 terms in a row."""
    return "+".join("(" + "+".join(terms[i:i + 40]) + ")" for i in range(0, len(terms), 40))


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
        body = f"{x0}" if x0 == x1 else f"({x0}+({x1 - x0:.1f})*(t-{a:.6f})/{b - a:.6f})"
        terms.append(f"gte(t,{a:.6f})*lt(t,{b:.6f})*{body}")
    return add(terms)


def _run(args: list[str], cwd: str) -> str:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-y", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"ffmpeg failed ({r.returncode}): {r.stderr[-1500:]}")
    return r.stderr


def render(otio_path, out_path, preset: dict, say=None) -> Path:
    from hive_render import beats
    return beats.render(otio_path, out_path, preset, say=say or beats.QUIET)
