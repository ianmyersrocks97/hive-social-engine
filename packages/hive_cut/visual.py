"""Shot cuts (PySceneDetect) and speaker-following 9:16 reframing (MediaPipe face landmarker, motion fallback)."""
from __future__ import annotations

import json
import statistics
import subprocess
import urllib.request

import numpy as np

from hive_core import WORK

SCENE_FPS = 8                  # frames/s fed to the detector; cuts land within 125 ms
SAMPLE_MS = 250                # reframe sampling, ~4 fps
DEAD_ZONE = 0.04               # ignore target moves smaller than this (fraction of source width)
MAX_PAN = 0.5                  # max pan speed, source widths per second
MODEL_URL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"


def _probe(path) -> tuple[int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


def _frames(path, w, h, fps, start_ms=None, dur_ms=None, scale_to=None):
    """Yield (w*h*3 uint8 BGR frames) from ffmpeg at `fps`, optionally for a window."""
    cmd = ["ffmpeg", "-v", "error"]
    if start_ms is not None:
        cmd += ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{dur_ms / 1000:.3f}"]
    cmd += ["-i", str(path), "-an", "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    n = w * h * 3
    try:
        while len(buf := p.stdout.read(n)) == n:
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        p.kill()
        p.wait()


def scenes(path) -> list[int]:
    """Shot cut times in ms. Low-res 8 fps frames go through ContentDetector directly: 36 min of 1080p60 is ~1 decode pass."""
    from scenedetect import FrameTimecode
    from scenedetect.detectors import ContentDetector
    det = ContentDetector(min_scene_len=SCENE_FPS)           # >= 1 s per shot
    cuts: list[int] = []
    for i, frame in enumerate(_frames(path, 192, 108, SCENE_FPS)):
        for c in det.process_frame(FrameTimecode(i, float(SCENE_FPS)), frame) or []:
            cuts.append(round(c.seconds * 1000))
    return sorted(set(cuts))


def _model() -> str:
    f = WORK / "models" / "face_landmarker.task"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".part")
        urllib.request.urlretrieve(MODEL_URL, tmp)
        tmp.replace(f)
    return str(f)


def _faces(landmarker, frame_bgr) -> list[dict]:
    import mediapipe as mp
    res = landmarker.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(frame_bgr[:, :, ::-1])))
    out = []
    for lm in res.face_landmarks:
        xs, ys = [p.x for p in lm], [p.y for p in lm]
        height = abs(lm[152].y - lm[10].y)
        if height < 0.02:
            continue
        out.append({"x": float(np.mean(xs)), "y": float(np.mean(ys)), "mouth": abs(lm[14].y - lm[13].y) / height})
    return out


def _speaker_xs(samples: list[list[dict]]) -> list[float | None]:
    """Track faces across samples; the track whose mouth opening varies most is the speaker. x per sample or None."""
    tracks: list[list[tuple[int, dict]]] = []
    for i, faces in enumerate(samples):
        for f in faces:
            near = [t for t in tracks if t[-1][0] >= i - 3 and abs(t[-1][1]["x"] - f["x"]) + abs(t[-1][1]["y"] - f["y"]) < 0.15]
            if not near:
                tracks.append([])
                near = [tracks[-1]]
            min(near, key=lambda t: abs(t[-1][1]["x"] - f["x"]) if t else 0).append((i, f))
    tracks = [t for t in tracks if len(t) >= 2]
    if not tracks:
        return [None] * len(samples)
    best = max(tracks, key=lambda t: (statistics.pvariance([f["mouth"] for _, f in t]) if len(t) >= 3 else 0, len(t)))
    xs: list[float | None] = [None] * len(samples)
    for i, f in best:
        xs[i] = f["x"]
    return xs


def _motion_xs(frames: list[np.ndarray]) -> list[float | None]:
    """Column centroid of frame-difference energy; None when nothing moves."""
    gray = [np.asarray(f[::4, ::4].mean(axis=2), np.float32) for f in frames]
    xs: list[float | None] = [None]
    for a, b in zip(gray, gray[1:]):
        col = (np.abs(b - a) > 20).sum(axis=0).astype(np.float64)
        xs.append(float((col * np.arange(len(col))).sum() / col.sum() / len(col)) if col.sum() > 0.002 * a.size else None)
    xs[0] = xs[1] if len(xs) > 1 else None
    return xs


def _follow(raw: list[float | None], lo: float, hi: float) -> list[float]:
    """Hold through gaps, median-smooth, then move with a dead zone and a speed limit; first value is a hard start."""
    held, last = [], None
    for v in raw:
        last = v if v is not None else last
        held.append(last)
    first = next((v for v in held if v is not None), 0.5)
    held = [first if v is None else v for v in held]
    sm = [statistics.median(held[max(0, i - 2):i + 3]) for i in range(len(held))]
    cur, out = min(max(sm[0], lo), hi), []
    step = MAX_PAN * SAMPLE_MS / 1000
    for t in sm:
        t = min(max(t, lo), hi)
        if abs(t - cur) > DEAD_ZONE:
            cur += max(-step, min(step, t - cur))
        out.append(round(cur, 4))
    return out


def reframe(path, start_ms: int, end_ms: int, scene_cuts: list[int]) -> list[dict]:
    """[{t: ms from clip start, x: 0..1 centre of the 9:16 crop}]. A shot cut is a hard jump: a keyframe 1 ms before the cut holds
    the old x, the next one is the new x."""
    from mediapipe.tasks import python as mpp
    from mediapipe.tasks.python import vision
    W, H = _probe(path)
    half = min(0.5, 0.5 * (9 / 16) * H / W)                 # half the crop width as a fraction of source width
    lo, hi = half, 1 - half
    dur = end_ms - start_ms
    fw = min(W, 1280)
    fh = round(H * fw / W / 2) * 2
    frames = list(_frames(path, fw, fh, 1000 // SAMPLE_MS, start_ms, dur))
    if not frames:
        return [{"t": 0, "x": 0.5}]
    opts = vision.FaceLandmarkerOptions(base_options=mpp.BaseOptions(model_asset_path=_model()), num_faces=4,
                                        min_face_detection_confidence=0.3, min_face_presence_confidence=0.3)
    with vision.FaceLandmarker.create_from_options(opts) as lm:
        faces = [_faces(lm, f) for f in frames]
    times = [i * SAMPLE_MS for i in range(len(frames))]
    bounds = [0] + [c - start_ms for c in scene_cuts if 500 < c - start_ms < dur - 500] + [dur + 1]
    out: list[dict] = []
    for a, b in zip(bounds, bounds[1:]):
        idx = [i for i, t in enumerate(times) if a <= t < b]
        if not idx:
            continue
        speaker = _speaker_xs([faces[i] for i in idx])
        motion = _motion_xs([frames[i] for i in idx]) if all(v is None for v in speaker) else speaker
        xs = _follow(motion, lo, hi)
        if a > 0 and out and out[-1]["t"] < a - 1:
            out.append({"t": a - 1, "x": out[-1]["x"]})
        for k, i in enumerate(idx):
            if k in (0, len(idx) - 1) or xs[k] != xs[k - 1] or xs[k] != xs[k + 1]:
                out.append({"t": a if k == 0 else times[i], "x": xs[k]})
    return out
