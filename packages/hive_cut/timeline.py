"""OpenTimelineIO read/write for one clip: V1 + A1 at the source frame rate, hive data in metadata["hive"]."""
from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path

import opentimelineio as otio


def _fps(path: str) -> float:
    """Real frame rate of the first video stream (60, 30, 30000/1001 ...)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate,r_frame_rate",
         "-of", "json", path], capture_output=True, text=True, check=True).stdout
    st = json.loads(out)["streams"][0]
    for key in ("avg_frame_rate", "r_frame_rate"):
        f = Fraction(st[key]) if st.get(key) and not st[key].startswith("0/") else None
        if f:
            return float(f)
    raise ValueError(f"no frame rate for {path}")


def _snap(rate: float) -> float:
    """NTSC rates must be exact (30000/1001), not 29.97, or Resolve drifts."""
    for n in (24, 30, 60, 120):
        if abs(rate - n * 1000 / 1001) < 0.01:
            return n * 1000 / 1001
    return round(rate, 3) if abs(rate - round(rate)) < 0.001 else rate


def write_otio(clip: dict, asset: dict, reframe: list, words: list, path) -> str:
    """clip: {start_ms,end_ms,title,tags,clip_id,...}; asset: {local_path,duration_ms,asset_id,...}.
    `reframe` ([{t,x}]) and `words` ([{s,e,w,p}]) must already be relative to the clip start; they are stored verbatim."""
    src = str(asset["local_path"])
    rate = _snap(asset.get("fps") or _fps(src))
    frames = lambda ms: round(ms * rate / 1000)           # noqa: E731
    start, end = int(clip["start_ms"]), int(clip["end_ms"])
    if end <= start:
        raise ValueError("clip end must be after start")
    url = str(Path(src).resolve())        # a plain path: Resolve 21 fails to import file:///...%20... URLs, and OBS names have spaces
    ref = otio.schema.ExternalReference(
        target_url=url, available_range=otio.opentime.TimeRange(
            otio.opentime.RationalTime(0, rate), otio.opentime.RationalTime(frames(asset["duration_ms"]), rate)))
    window = otio.opentime.TimeRange(otio.opentime.RationalTime(frames(start), rate),
                                     otio.opentime.RationalTime(frames(end) - frames(start), rate))
    name = clip.get("clip_id") or f"{start}-{end}"
    tl = otio.schema.Timeline(name=name)
    for kind, label in ((otio.schema.TrackKind.Video, "V1"), (otio.schema.TrackKind.Audio, "A1")):
        track = otio.schema.Track(name=label, kind=kind)
        track.append(otio.schema.Clip(name=clip.get("title") or name, media_reference=ref.clone(), source_range=window))
        tl.tracks.append(track)
    hive = {"clip": clip, "asset": {k: v for k, v in asset.items() if k != "markers"} | {"fps": rate},
            "reframe": reframe, "words": words}
    tl.metadata["hive"] = json.loads(json.dumps(hive, default=str))      # plain JSON types only
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    otio.adapters.write_to_file(tl, str(tmp), adapter_name="otio_json")
    tmp.replace(path)
    return str(path)


def read_otio(path) -> dict:
    """-> {"clip","asset","reframe","words"} exactly as written, plus "source_range_ms": [start,end] read from the timeline."""
    tl = otio.adapters.read_from_file(str(path), adapter_name="otio_json")
    hive = json.loads(json.dumps(tl.metadata["hive"], default=lambda o: dict(o) if hasattr(o, "keys") else list(o)))
    rng = tl.video_tracks()[0][0].source_range
    hive["source_range_ms"] = [round(rng.start_time.to_seconds() * 1000),
                               round(rng.end_time_exclusive().to_seconds() * 1000)]
    return hive
