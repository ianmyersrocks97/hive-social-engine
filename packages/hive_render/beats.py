"""Re-render only what changed. A clip is cut into beats (about 3 s, split where nothing is on screen: between caption groups, at shot
changes). Each beat's finished picture is cached under a hash of everything that shapes it; the rest is joined without re-encoding.

The frame grid is the recording's clock (frame n shows time n/fps), not the clip's: a beat keeps its key when the start or end is dragged.
Everything below counts in frames: source frames for ranges, output frames (0 = first frame of the finished clip) for what is on screen."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from hive_core import WORK, config
from hive_render import captions, fast

CACHE = WORK / "cache"
LIMIT = float(os.environ.get("HIVE_CACHE_GB", "4")) * 2**30
WINDOW, APART = 3, 15          # one join per 3 s of recording, never closer than 15 frames
QUIET = lambda _msg: None      # noqa: E731
log = logging.getLogger(__name__)


# ---------------------------------------------------------------- cache
def digest(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:32]


def file_id(p) -> list:
    st = os.stat(p)
    return [Path(p).name, st.st_size, st.st_mtime_ns]


@functools.lru_cache(1)
def version() -> str:
    """Any change to this package, its assets or the tools makes every cached piece stale."""
    here = Path(__file__).parent
    code = [[p.name, hashlib.sha256(p.read_bytes()).hexdigest()] for p in sorted(here.rglob("*")) if p.is_file() and "__pycache__" not in p.parts]
    out = lambda *a: subprocess.run(a, capture_output=True, text=True).stdout.splitlines()[:1]        # noqa: E731
    tools = config("styles")["tools"]
    files = [file_id(p) for p in (Path(tools["node"]) / "package-lock.json", Path(tools["ntsc"])) if p.exists()]
    from importlib.metadata import PackageNotFoundError, version as v
    try:
        caps = v("pycaps")
    except PackageNotFoundError:
        caps = ""
    # two GPU drivers may write different stream headers, and beats with different headers cannot be joined
    gpu = out("nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader") if shutil.which("nvidia-smi") else []
    return digest([code, out("ffmpeg", "-version"), gpu, files, caps])


def cached(c: dict, kind: str, what, ext: str, make) -> Path:
    """The file for `what`, made by make(path) if it is not there. Only a finished file ever gets its name."""
    p = CACHE / f"{kind}_{digest([version(), what])}.{ext}"
    if p.exists():
        os.utime(p)
    else:
        tmp = c["dir"] / f"{p.stem}.{ext}"
        make(tmp)
        os.replace(tmp, p)
    c["used"].add(p)
    return p


def prune(keep: set[Path]) -> None:
    """Oldest out first until the cache fits its limit. `keep` = pieces of the clip that was just made."""
    files = []
    for p in CACHE.iterdir():
        try:
            files += [(p.stat(), p)] if p.is_file() else []
        except FileNotFoundError:                                 # another clean-up was faster
            pass
    files.sort(key=lambda x: x[0].st_mtime)
    total = sum(s.st_size for s, _ in files)
    for s, p in files:
        if total <= LIMIT:
            break
        if p in keep or time.time() - s.st_mtime < 6 * 3600:      # another render may be about to join these, and a styled one takes long
            continue
        try:
            p.unlink(missing_ok=True)
            total -= s.st_size
        except PermissionError:                                   # someone is watching it
            pass
    for d in CACHE.glob("tmp_*"):          # work folders of a render that was killed
        if d.is_dir() and time.time() - d.stat().st_mtime > 86400:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- time
def out_frame(chunks: list[tuple[int, int]], n: int) -> int:
    """Source frame -> output frame. A frame that was cut out lands on the join."""
    base = 0
    for a, b in chunks:
        if n < b:
            return base + max(n - a, 0)
        base += b - a
    return base


def src_frames(chunks: list[tuple[int, int]], a: int, b: int) -> list[tuple[int, int]]:
    """Output range -> the source ranges it shows."""
    out, base = [], 0
    for x, y in chunks:
        lo, hi = max(a, base), min(b, base + y - x)
        if lo < hi:
            out.append((x + lo - base, x + hi - base))
        base += y - x
    return out


def bounds(c: dict) -> list[int]:
    """Where beats start and end. One join per window of the recording's clock, so an edit moves only the joins next to it."""
    chunks, n, win = c["chunks"], c["n"], WINDOW * c["fps"]
    options: dict[int, int] = {}                          # output frame -> how good a place for a join
    end = 0
    for g in c["groups"]:
        if g[0]["s"] >= end:
            options[g[0]["s"]] = g[0]["s"] - end          # the longer the pause before it, the better
        end = max(end, g[-1]["e"])
    spoken = [(g[0]["s"], g[-1]["e"]) for g in c["groups"]] + [(r["t"], r["end"]) for r in c["rows"] if r["kind"] == "broll"]
    shots = [out_frame(chunks, c["f0"] + math.ceil(run[0][0] * c["fps"] / 1000 - 0.01)) for run in fast.shots(c["reframe"])[1:]]
    options.update({s: win for s in shots})
    pick: dict[int, tuple] = {}
    grid = lambda f: src_frames(chunks, f, f + 1)[0][0]        # noqa: E731
    first = [out_frame(chunks, w * win + win // 2) for w in range(chunks[0][0] // win, chunks[-1][1] // win + 1)]        # nothing better: mid-window
    for f, good in [*((f, -1) for f in first), *options.items()]:
        if not APART <= f <= n - APART or any(a < f < b for a, b in spoken):
            continue
        w, at = divmod(grid(f), win)
        if at >= APART and (good, -f) > pick.get(w, (-2, 0)):
            pick[w] = (good, -f)
    cuts = sorted(-f for _, f in pick.values())
    cuts = [f for i, f in enumerate(cuts) if not i or f - cuts[i - 1] >= APART]
    return [0, *cuts, n]


# ---------------------------------------------------------------- what a beat is made of
def _shift(items: list[dict], a: int, b: int) -> list[dict]:
    """Things on screen in output frames [a, b), with times counted from a."""
    lo, hi = ("s", "e") if items and "s" in items[0] else ("t", "end")
    return [{**x, lo: x[lo] - a, hi: x[hi] - a} for x in items if x[lo] < b and x[hi] > a]


def groups_in(c: dict, a: int, b: int) -> list[list[dict]]:
    return [[{**w, "s": w["s"] - a, "e": w["e"] - a} for w in g] for g in c["groups"] if g[0]["s"] < b and g[-1]["e"] > a]


def key(c: dict, a: int, b: int) -> str:
    """Everything that shapes output frames [a, b). Leave something out and a stale beat is shown: when in doubt, add it."""
    src = src_frames(c["chunks"], a, b)
    crop = [round(c["crop_x"]((n - c["f0"]) / c["fps"])) for x, y in src for n in range(x, y)]
    extra = [[a, c["n"]] if "motion" in c["steps"] else 0,         # its progress bar runs over the whole clip
             [r["text"] for r in c["rows"] if r["kind"] in ("diagram", "step")], [r["i"] for r in c["rows"] if r["kind"] == "step" and r["end"] <= a],       # the diagram: all of it is visible, some is lit
             sorted({r["kind"] for r in c["rows"]}), c["channel_name"]]
    return digest([version(), c["src_id"], c["size"], src, digest(crop), groups_in(c, a, b), _shift(c["rows"], a, b), extra, c["style"], c["steps"],
                   c["preset"]["fast"], c["preset"]["captions"]])


# ---------------------------------------------------------------- picture
def _seek(c: dict, sec: float) -> float:
    """Where to start reading so that the frame on screen at `sec` is among what comes. A .ts has no list of keyframes: a jump lands anywhere,
    and nothing is shown until the next keyframe. So look what a jump gives, and step back until it is early enough."""
    at, back = max(sec - 1, 0), 1
    while c.get("loose") and at > 0:
        r = subprocess.run(["ffmpeg", "-v", "error", "-copyts", "-noaccurate_seek", "-ss", f"{at:.6f}", "-i", str(c["src"]), "-map", "0:v:0", "-vf", "settb=1/1000", "-fps_mode", "passthrough",
                            "-enc_time_base", "1:1000", "-frames:v", "1", "-f", "framecrc", "-"], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
        first = [x for x in r.splitlines() if x and x[0] != "#"]
        if first and int(first[0].split(",")[2]) / 1000 - float(c["t0"]) <= sec:
            break
        back *= 4
        at = max(sec - back, 0)
    return at


def _input(c: dict, a: int, b: int) -> tuple[list, str]:
    """ffmpeg input + filters that give exactly output frames [a, b) of the reframed recording, whatever run they are made in."""
    fps, src = c["fps"], src_frames(c["chunks"], a, b)
    lo, hi = src[0][0], src[-1][1]
    seek = _seek(c, lo / fps)
    show = fast.add([f"between(n,{x - lo},{y - lo - 1})" for x, y in src])
    w, h = c["preset"]["fast"]["width"], c["preset"]["fast"]["height"]
    vf = [f"setpts=PTS-({c['t0']})/TB", f"fps={fps}:start_time={lo / fps:.9f}", "tpad=stop=-1:stop_mode=clone",       # the picture may end before the sound does
          f"trim=end_pts={hi}", f"setpts=PTS-{c['f0']}", f"crop=w={c['crop_w']}:h={c['size'][1]}:y=0:x='{c['crop_expr']}'", f"select='{show}'",
          f"setpts=N/({fps}*TB)", f"scale={w}:{h}:flags=lanczos"]
    # not accurate on purpose: the frame on screen at `lo` may have been recorded long before it (a still picture), and only the keyframe before it is sure to be
    return ["-copyts", "-noaccurate_seek", "-ss", f"{seek:.6f}", "-i", str(c["src"])], ",".join(vf)


def _encode(c: dict, in_args: list, vf: str, cuts: list[int], ass: str = "") -> None:
    """Final NVENC pass over a run of beats: each one starts on its own keyframe and goes to the cache as a bare stream. No B-frames:
    frames are stored in the order they are shown, so a join is plain concatenation."""
    f, d = c["preset"]["fast"], Path(tempfile.mkdtemp(dir=c["dir"]))
    a, rel = cuts[0], [x - cuts[0] for x in cuts[1:-1]]
    fmt = "hevc" if "hevc" in f["codec"] else "h264"
    if ass:
        (d / "c.ass").write_text(ass, "utf-8")
        vf += ",ass=c.ass"
    (d / "vf.txt").write_text(vf + ",format=yuv420p", "utf-8")
    split = ["-force_key_frames", "expr:" + fast.add([f"eq(n,{x})" for x in rel]), "-segment_frames", ",".join(map(str, rel))] if rel else ["-segment_time", "99999"]
    fast._run([*in_args, "-map", "0:v:0", "-an", "-dn", "-sn", "-/filter:v", "vf.txt", "-fps_mode", "passthrough", "-c:v", f["codec"], "-preset", f["preset"], "-rc", "vbr", "-cq", str(f["cq"]),
               "-b:v", "0", "-bf", "0", "-forced-idr", "1", "-bsf:v", "dump_extra=freq=keyframe", *split, "-f", "segment", "-segment_format", fmt, "%04d.bin"], str(d))
    made = sorted(d.glob("*.bin"))
    want = [y - x for x, y in zip(cuts, cuts[1:])]
    got = [frames(p, fmt) for p in made]
    if got != want:
        raise RuntimeError(f"beats from frame {a} have {got} frames, wanted {want}")
    for p, x, y in zip(made, cuts, cuts[1:]):
        os.replace(p, beat_path(c, x, y))


def beat_path(c: dict, a: int, b: int) -> Path:
    return CACHE / f"beat_{key(c, a, b)}.bin"


def frames(path, fmt: str = "") -> int:
    out = subprocess.run(["ffprobe", "-v", "error", *(["-f", fmt] if fmt else []), "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return int(re.findall(r"\d+", out)[0])


def picture(c: dict, say) -> list[Path]:
    """Every beat of the clip in order, making only the missing ones. Neighbours are made in one go."""
    from hive_render import styles
    cuts = bounds(c)
    beats = list(zip(cuts, cuts[1:]))
    paths = [beat_path(c, a, b) for a, b in beats]
    c["used"].update(paths)
    todo = [i for i, p in enumerate(paths) if not p.exists()]
    for p in paths:
        if p.exists():
            os.utime(p)
    c["made"], c["beats"] = len(todo), len(beats)
    runs: list[list[int]] = []
    for i in todo:
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    done = 0
    for run in runs:
        a, b = beats[run[0]][0], beats[run[-1]][1]
        what = f"part {done + 1}" + (f" to {done + len(run)}" if len(run) > 1 else "") + f" of {len(todo)}"
        done += len(run)
        say(f"Drawing {what} ({len(beats) - len(todo)} of {len(beats)} kept)")
        mine = [a, *(beats[i][1] for i in run)]
        if not c["steps"]:
            ms = 1000 / c["fps"]
            # half a frame early: a time right on a frame can be read as just after it, and the caption would come a frame late
            groups = [[{**w, "s": (w["s"] - 0.5) * ms, "e": (w["e"] - 0.5) * ms} for w in g] for g in groups_in(c, a, b)]
            _encode(c, *_input(c, a, b), mine, captions.ass([], c["preset"], groups))
            continue
        d = Path(tempfile.mkdtemp(dir=c["dir"]))
        more = min(b + 3, c["n"])                          # a tool that loses its last frame must not leave a hole at the join
        in_args, vf = _input(c, a, more)
        (d / "vf.txt").write_text(vf + ",format=yuv420p", "utf-8")
        fast._run([*in_args, "-map", "0:v:0", "-an", "-/filter:v", "vf.txt", "-fps_mode", "passthrough", *styles.NV, "base.mp4"], str(d))
        cur = styles.draw(d / "base.mp4", c, a, more, d, lambda s: say(f"Drawing {what}: {s}"))
        _encode(c, ["-i", str(cur)], f"scale={c['preset']['fast']['width']}:{c['preset']['fast']['height']}:flags=lanczos,fps={c['fps']},tpad=stop_duration=0.1:stop_mode=clone,trim=end_frame={b - a}", mine)
        shutil.rmtree(d, ignore_errors=True)
    return paths


# ---------------------------------------------------------------- sound
def _measured(path, ln: str) -> str:
    log_ = fast._run(["-i", str(path), "-af", ln + ":print_format=json", "-f", "null", "-"], str(Path(path).parent))
    m = json.loads(re.findall(r"\{[^{}]*\}", log_)[-1])
    if not math.isfinite(float(m["input_i"])):
        return "anull"
    return (f"{ln}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":offset={m['target_offset']}:linear=true")


def _loud(c: dict) -> str:
    f = c["preset"]["fast"]
    return f"loudnorm=I={f['loudness_lufs']}:TP={f['true_peak_db']}:LRA=11"


def _exact(c: dict, n: int) -> str:
    """loudnorm stamps the last seconds of a quiet clip up to a tenth late: number the samples again, and give n frames of sound."""
    return f",aresample=48000,asetpts=N/SR/TB,apad,atrim=end_sample={round(n * 48000 / c['fps'])}"


def spoken(c: dict) -> Path:
    """The clip's own sound, before anything is cut or added. Looks get it at an even loudness: that is what auto-editor and the memes expect."""
    a, b, fps = c["f0"], c["f1"], c["fps"]

    def make(out):
        raw = c["dir"] / "raw.wav" if c["steps"] else out
        fast._run(["-ss", f"{a / fps:.6f}", "-i", str(c["src"]), "-map", "0:a:0", "-af", f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad,atrim=end_sample={round((b - a) * 48000 / fps)}", str(raw)], str(c["dir"]))
        if c["steps"]:
            fast._run(["-i", str(raw), "-af", _measured(raw, _loud(c)) + _exact(c, b - a), str(out)], str(c["dir"]))
    return cached(c, "voice", [c["src_id"], a, b, fps, c["steps"] and _loud(c)], "wav", make)


def sound(c: dict, say) -> Path:
    """One pass over the whole clip: loudness is a property of all of it, and it costs a second or two."""
    from hive_render import styles
    wav = spoken(c)
    rate = 48000 / c["fps"]
    parts = [(round((a - c["f0"]) * rate), round((b - c["f0"]) * rate)) for a, b in c["chunks"]]
    if len(parts) > 1 or c["n"] != c["f1"] - c["f0"]:
        src = wav

        def cut(out):
            (c["dir"] / "a.txt").write_text(f"asplit={len(parts)}" + "".join(f"[i{i}]" for i in range(len(parts))) + ";"
                + ";".join(f"[i{i}]atrim=start_sample={a}:end_sample={b},asetpts=PTS-STARTPTS[o{i}]" for i, (a, b) in enumerate(parts)) + ";"
                + "".join(f"[o{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1", "utf-8")
            fast._run(["-i", str(src), "-/filter_complex", "a.txt", str(out)], str(c["dir"]))
        wav = cached(c, "cut", [src.name, parts], "wav", cut)
    if c["steps"]:
        wav = styles.sound(wav, c, say)

    def finish(out):
        fast._run(["-i", str(wav), "-af", _measured(wav, _loud(c)) + _exact(c, c["n"]), "-c:a", "aac", "-b:a", c["preset"]["fast"]["audio_bitrate"], str(out)], str(c["dir"]))
    return cached(c, "sound", [wav.name, _loud(c), c["preset"]["fast"]["audio_bitrate"]], "m4a", finish)


# ---------------------------------------------------------------- the clip
def open_clip(otio_path, preset: dict, style: str, channel: str, d: Path) -> dict:
    """Everything known about a clip before a frame is drawn."""
    from hive_cut import timeline
    from hive_render import styles
    tl, f = timeline.read_otio(otio_path), preset["fast"]
    fps, src, clip = f["fps"], tl["asset"]["local_path"], tl["clip"]
    f0, f1 = (round(ms * fps / 1000) for ms in tl["source_range_ms"])
    p = fast.probe(src)
    crop_w = int(p["h"] * 9 / 16) // 2 * 2
    ms, start = 1000 / fps, clip["start_ms"]
    # from the first frame, which is up to half a frame off the clip's start; a hair early, so a jump right on a frame is on the same side in every trim
    reframe = [{**k, "t": k["t"] + start - f0 * ms - 0.01} for k in tl["reframe"]]
    expr = fast.crop_x_expr(reframe, p["w"], crop_w)
    code = compile(expr, "crop", "eval")          # our own expression, from numbers only
    names = {"gte": lambda a, b: a >= b, "lt": lambda a, b: a < b}
    form = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time,format_name", "-of", "json", str(src)], capture_output=True, text=True).stdout or "{}").get("format", {})
    t0 = form.get("start_time", "")
    c = {"dir": d, "used": set(), "src": src, "src_id": [tl["asset"].get("asset_id"), *file_id(src)], "t0": t0 if re.fullmatch(r"-?[\d.]+", t0) else "0", "loose": "mpegts" in form.get("format_name", ""), "size": [p["w"], p["h"]], "fps": fps,
         "f0": f0, "f1": f1, "crop_w": crop_w, "crop_expr": expr, "crop_x": lambda t: eval(code, {"__builtins__": {}}, {**names, "t": t}), "preset": preset, "reframe": reframe,
         "style": style, "steps": {}, "channel": channel, "channel_name": (config("channels")["channels"].get(channel) or {}).get("name", channel), "clip_id": clip.get("clip_id") or "", "title": clip.get("title") or "", "chunks": [(f0, f1)], "rows": []}
    # word times on the frame grid of the recording: which frame a caption changes on must not depend on where the clip starts
    snap = lambda t: round((start + t) * fps / 1000) - f0        # noqa: E731
    words = [{"w": w["w"], "s": max(snap(w["s"]), 0), "e": max(snap(w["e"]), snap(w["s"]) + 1)} for w in tl["words"] if w["e"] > max(w["s"], 0) and snap(w["s"]) < f1 - f0]
    words = [{**w, "s": w["s"] * ms, "e": w["e"] * ms} for w in words if w["e"] > w["s"]]
    if style != "fast":
        c["steps"] = config("styles")["styles"][style]
        if unknown := set(c["steps"]) - dict(styles.STEPS).keys():
            raise ValueError(f"unknown step in styles.yaml {style}: {unknown}")
        if "cut" in c["steps"]:
            kept = styles.kept(spoken(c), words, c["steps"]["cut"], c)
            c["chunks"] = [(f0 + a, f0 + b) for a, b in kept]
            words = styles.remap(words, [(a * ms, b * ms) for a, b in kept])
    c["n"], c["words"] = sum(b - a for a, b in c["chunks"]), words
    groups = styles.fit_groups(words) if c["steps"] else captions._groups(words, preset["captions"]["max_words"])
    hold = 0 if c["steps"] else 200                       # fast captions stay up at least this long
    c["groups"] = [[{"w": w["w"].strip(), "s": round(w["s"] / ms), "e": max(round(w["e"] / ms), round((w["s"] + hold) / ms))} for w in g] for g in groups]
    if c["steps"]:
        c["rows"] = styles.rows(c)
    return c


def render(otio_path, out_path, preset: dict, style: str = "fast", channel: str = "", say=QUIET) -> Path:
    """The finished mp4. out_path is only replaced by a checked file."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    f = preset["fast"]
    with tempfile.TemporaryDirectory(prefix="tmp_", dir=CACHE, ignore_cleanup_errors=True) as tmp:
        say("Reading the clip")
        c = open_clip(otio_path, preset, style, channel, Path(tmp))
        beats = picture(c, say)
        say("Mixing the sound")
        voice = sound(c, say)
        say("Joining")
        with open(c["dir"] / "all.bin", "wb") as w:
            for p in beats:
                w.write(p.read_bytes())
        part = out_path.with_name(out_path.stem + ".part.mp4")
        try:
            fast._run(["-f", "hevc" if "hevc" in f["codec"] else "h264", "-framerate", str(f["fps"]), "-i", "all.bin", "-i", str(voice), "-map", "0:v", "-map", "1:a", "-c", "copy",
                       "-bsf:v", f"setts=ts=N/({f['fps']}*TB)", "-movflags", "+faststart", str(part.resolve())], tmp)
            p, n = fast.probe(part), frames(part)
            if n != c["n"] or not p["audio"] or (p["w"], p["h"]) != (f["width"], f["height"]) or abs(p["dur_ms"] - c["n"] * 1000 / f["fps"]) > 60:
                for b in beats:                       # one of them is damaged: the next try makes them again
                    with contextlib.suppress(PermissionError):
                        b.unlink(missing_ok=True)
                raise RuntimeError(f"render verification failed: {n} frames of {c['n']}, {p}")
            os.replace(part, out_path)
        finally:
            part.unlink(missing_ok=True)
        log.info("%s %s: %d of %d beats drawn", c["clip_id"], style, c["made"], c["beats"])
        prune(c["used"])
    return out_path
