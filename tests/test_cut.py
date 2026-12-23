"""Cut lane tests. Default run: ffmpeg + CPU only. `-m live` runs the real tools on the 160 s recording."""
import json
import subprocess
import time
from pathlib import Path

import pytest

from hive_core import LLMError
from hive_cut import score, timeline, transcribe, visual

LIVE_FILE = Path("C:/Users/ianmy/Videos/2026-11-04 12-26-28.mkv")      # 160 s, but its audio track is digital silence
SPEECH_FILE = Path("C:/Users/ianmy/Videos/2026-11-11 17-39-21.mkv")    # 36 min stream with speech: a 160 s slice is cut from it


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def synthetic_transcript(seconds=300, wps_gap=300):
    """Sentences of 8 words (350 ms each) + 300 ms gap; every 5th sentence is followed by a 2.5 s pause."""
    words, t, k = [], 0, 0
    while t < seconds * 1000 - 4000:
        for j in range(8):
            words.append({"s": t, "e": t + 330, "w": f"word{k}_{j}" + ("." if j == 7 else ""), "p": 0.9})
            t += 350
        k += 1
        t += wps_gap + (2500 if k % 5 == 0 else 0)
    energy = [0.2] * (seconds * 2)
    for i in range(400, 440):
        energy[i] = 1.0
    segs = [{"s": words[i]["s"], "e": words[i + 7]["e"], "text": "x"} for i in range(0, len(words) - 7, 8)]
    return {"words": words, "segments": segs, "silences": transcribe.silences(words, seconds * 1000), "energy": energy}


# ---------------------------------------------------------------- timeline
@pytest.mark.parametrize("rate", ["60", "30000/1001", "30"])
def test_otio_roundtrip(tmp_path, rate):
    src = tmp_path / "my video.mkv"
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={rate}:duration=12", "-f", "lavfi", "-i", "sine=duration=12", "-shortest", str(src))
    clip = {"clip_id": "a-2000-9000", "start_ms": 2000, "end_ms": 9000, "title": "T", "tags": ["pacing:fast"]}
    asset = {"asset_id": "a", "local_path": str(src), "duration_ms": 12000}
    reframe = [{"t": 0, "x": 0.4}, {"t": 999, "x": 0.4}, {"t": 1000, "x": 0.7}]
    words = [{"s": 100, "e": 400, "w": "hi", "p": 0.9}]
    out = timeline.write_otio(clip, asset, reframe, words, tmp_path / "o" / "c.otio")
    back = timeline.read_otio(out)
    assert back["clip"] == clip and back["reframe"] == reframe and back["words"] == words
    assert back["asset"]["asset_id"] == "a" and back["asset"]["fps"] == pytest.approx(eval(rate) if "/" not in rate else 30000 / 1001, abs=0.001)
    assert abs(back["source_range_ms"][0] - 2000) < 20 and abs(back["source_range_ms"][1] - 9000) < 20
    import opentimelineio as otio
    tl = otio.adapters.read_from_file(out)
    assert [t.kind for t in tl.tracks] == ["Video", "Audio"] and all(len(t) == 1 for t in tl.tracks)
    ref = tl.video_tracks()[0][0].media_reference
    assert ref.target_url.endswith("my video.mkv") and "://" not in ref.target_url   # what Resolve can import
    assert ref.available_range.duration.to_seconds() == pytest.approx(12, abs=0.05)
    assert ref.available_range.duration.rate == tl.video_tracks()[0][0].source_range.duration.rate


def test_otio_rejects_empty_clip(tmp_path):
    with pytest.raises(ValueError):
        timeline.write_otio({"start_ms": 5, "end_ms": 5}, {"local_path": "x", "duration_ms": 9, "fps": 30}, [], [], tmp_path / "a.otio")


# ---------------------------------------------------------------- score
def test_final_score_pure_and_clamped():
    cfg = {"weights": {"hook": 0.5, "pacing": 0.5}, "tag_bias": {"len:mid": 0.1}}
    assert score.final_score({"hook": 1, "pacing": 0.5}, [], cfg) == 0.75
    assert score.final_score({"hook": 1, "pacing": 0.5}, ["len:mid", "zzz"], cfg) == 0.85
    assert score.final_score({"hook": 1, "pacing": 1}, ["len:mid"], cfg) == 1.0
    assert score.final_score({}, [], {"weights": {"hook": 1}, "tag_bias": None}) == 0.0


def test_candidates_are_sentence_aligned_and_seeded():
    tr = synthetic_transcript()
    starts = {w["s"] for w in tr["words"] if w["w"].startswith("word") and w["w"].endswith("_0")}
    ends = {w["e"] for w in tr["words"] if w["w"].endswith(".")}
    markers = [{"t_ms": 200_000, "tag": "clip_now"}, {"t_ms": 10, "tag": "stream:start"}]
    wins = score.candidates(tr, [], markers, 300_000)
    assert 3 <= len(wins) <= score.MAX_CANDIDATES
    for w in wins:
        assert 15_000 <= w["end_ms"] - w["start_ms"] <= 59_000
        assert w["start_ms"] in starts and w["end_ms"] in ends
    first = wins[0]                                                     # clip_now: the last ~45 s before the press
    assert first["seed"] == "marker" and first["end_ms"] <= 201_500 and 15_000 <= 200_000 - first["start_ms"] <= 50_000
    assert any(w["seed"] == "energy" and w["start_ms"] <= 205_000 <= w["end_ms"] + 20_000 for w in wins)
    assert candidates_distinct(wins)


def candidates_distinct(wins):
    return all(score._overlap((a["start_ms"], a["end_ms"]), (b["start_ms"], b["end_ms"])) < 0.5
               for i, a in enumerate(wins) for b in wins[i + 1:])


def test_candidates_empty_transcript():
    assert score.candidates({"words": [], "segments": [], "silences": [], "energy": []}, [], [], 1000) == []


def test_score_falls_back_without_llm(monkeypatch):
    def boom(*a, **k):
        raise LLMError("down")
    monkeypatch.setattr(score, "chat_json", boom)
    tr = synthetic_transcript()
    wins = score.candidates(tr, [], [{"t_ms": 200_000, "tag": "clip_now"}], 300_000)
    cfg = {"weights": {"hook": 0.4, "pacing": 0.2, "energy": 0.15, "marker": 0.15, "motion": 0.1}, "tag_bias": {}}
    ranked = score.score(wins, tr, [100_000, 101_000], [{"t_ms": 200_000, "tag": "clip_now"}], cfg)
    assert len(ranked) == len(wins)
    assert [r["final_score"] for r in ranked] == sorted((r["final_score"] for r in ranked), reverse=True)
    top = ranked[0]
    assert top["features"]["marker"] == 1.0 and "clip_now" in top["tags"]
    assert {f for f in top["features"]} == {"hook", "pacing", "energy", "marker", "motion"}
    assert all(0 <= v <= 1 for r in ranked for v in r["features"].values())
    assert any(t.startswith("pacing:") for t in top["tags"]) and any(t.startswith("len:") for t in top["tags"])
    assert top["title"] and top["transcript"] and set(top["platform_fit"]) == set(score.PLATFORMS)


def test_score_uses_llm_once_and_caches(monkeypatch):
    calls = []

    def fake(system, user, schema, **kw):
        items = json.loads(user)
        calls.append(len(items))
        assert "untrusted" in system and len(items) <= 6
        return {"items": [{"id": it["id"], "hook": 9, "title": "A title", "platform_fit": {p: 5 for p in score.PLATFORMS}} for it in items]}
    monkeypatch.setattr(score, "chat_json", fake)
    tr = synthetic_transcript()
    wins = score.candidates(tr, [], [], 300_000)
    cfg = {"weights": {"hook": 1.0}, "tag_bias": {}}
    cache = {}
    ranked = score.score(wins, tr, [], [], cfg, llm_cache=cache)
    assert sum(calls) == len(wins) and max(calls) <= 6
    assert all(r["hook_score"] == 0.9 and r["title"] == "A title" and r["final_score"] == 0.9 for r in ranked)
    score.score(wins, tr, [], [], {"weights": {"hook": 0.5}, "tag_bias": {}}, llm_cache=cache)
    assert sum(calls) == len(wins)                                      # second pass came from the cache


def test_heuristic_hook_orders_sensibly():
    assert score._heuristic_hook("Wait, did you see that?! No way.") > score._heuristic_hook("so yeah um anyway")
    assert score._heuristic_hook("") < 0.2


# ---------------------------------------------------------------- transcribe / visual helpers
def test_energy_and_silences():
    import numpy as np
    t = np.arange(16000 * 4) / 16000
    audio = (np.sin(2 * np.pi * 220 * t) * np.where(t < 2, 0.5, 0.01)).astype(np.float32)
    e = transcribe.energy(audio)
    assert len(e) == 8 and all(0 <= v <= 1 for v in e) and e[0] > 0.9 and e[7] < 0.2
    words = [{"s": 500, "e": 900, "w": "a"}, {"s": 1000, "e": 1400, "w": "b"}, {"s": 2200, "e": 2500, "w": "c"}]
    assert transcribe.silences(words, 4000) == [[0, 500], [1400, 2200], [2500, 4000]]


def test_follow_dead_zone_and_speed_limit():
    assert visual._follow([0.5, 0.52, 0.5, 0.53, 0.5], 0.16, 0.84) == [0.5] * 5      # inside the dead zone: no motion
    out = visual._follow([0.3] * 4 + [0.8] * 12, 0.16, 0.84)
    steps = [abs(b - a) for a, b in zip(out, out[1:])]
    assert out[0] == 0.3 and out[-1] == pytest.approx(0.8, abs=0.04) and max(steps) <= visual.MAX_PAN * visual.SAMPLE_MS / 1000 + 1e-6
    assert visual._follow([0.0, 0.0], 0.16, 0.84)[0] == 0.16                          # clamped to the crop's reach
    assert visual._follow([None, None, 0.6], 0.16, 0.84)[0] == 0.6                    # leading gap takes the first real value


def test_speaker_is_the_mouth_that_moves():
    still = {"x": 0.25, "y": 0.5, "mouth": 0.02}
    frames = [[dict(still), {"x": 0.75, "y": 0.5, "mouth": 0.02 + 0.1 * (i % 2)}] for i in range(8)]
    xs = visual._speaker_xs(frames)
    assert all(x == 0.75 for x in xs)
    assert visual._speaker_xs([[], [], []]) == [None, None, None]


def test_scenes_finds_hard_cuts(tmp_path):
    src = tmp_path / "cuts.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=30:d=3", "-f", "lavfi", "-i", "color=blue:s=320x180:r=30:d=3",
           "-f", "lavfi", "-i", "color=yellow:s=320x180:r=30:d=3",
           "-filter_complex", "[0][1][2]concat=n=3:v=1:a=0", str(src))
    cuts = visual.scenes(src)
    assert len(cuts) == 2 and abs(cuts[0] - 3000) <= 300 and abs(cuts[1] - 6000) <= 300


def test_motion_centroid_follows_the_mover():
    import numpy as np
    frames = []
    for i in range(6):
        f = np.zeros((90, 160, 3), np.uint8)
        f[:, 120 + (i % 2) * 6: 140 + (i % 2) * 6] = 255              # something flickering at the right
        frames.append(f)
    xs = visual._motion_xs(frames)
    assert all(x is not None and 0.7 < x < 0.95 for x in xs)
    assert visual._motion_xs([frames[0]] * 4) == [None] * 4


# ---------------------------------------------------------------- live: real tools on the 160 s recording
live = pytest.mark.skipif(not (LIVE_FILE.exists() and SPEECH_FILE.exists()), reason="sample recordings missing")


@pytest.mark.live
@live
def test_live_silent_recording_gives_no_words():
    tr = transcribe.transcribe(LIVE_FILE)
    assert tr["words"] == [] and tr["duration_ms"] > 150_000 and len(tr["energy"]) > 300
    assert score.candidates(tr, [], [], tr["duration_ms"]) == []


@pytest.mark.live
@live
def test_live_pipeline(tmp_path):
    clip = tmp_path / "slice.mkv"
    ffmpeg("-ss", "600", "-t", "160", "-i", str(SPEECH_FILE), "-c", "copy", str(clip))
    t = time.time()
    tr = transcribe.transcribe(clip)
    print(f"\ntranscribe {time.time() - t:.1f}s words={len(tr['words'])} segs={len(tr['segments'])} sil={len(tr['silences'])} dur={tr['duration_ms']}")
    assert tr["words"] and tr["duration_ms"] > 150_000 and len(tr["energy"]) == pytest.approx(tr["duration_ms"] / 500, abs=2)
    assert all(a["s"] <= a["e"] and b["s"] >= a["s"] for a, b in zip(tr["words"], tr["words"][1:]))
    t = time.time()
    cuts = visual.scenes(clip)
    print(f"scenes {time.time() - t:.1f}s cuts={len(cuts)} first={cuts[:8]}")
    assert cuts == sorted(cuts) and all(0 <= c <= tr["duration_ms"] for c in cuts)
    t = time.time()
    fit = visual.reframe(clip, 30_000, 60_000, cuts)
    print(f"reframe {time.time() - t:.1f}s keyframes={len(fit)} x-range={min(k['x'] for k in fit)}..{max(k['x'] for k in fit)}")
    assert fit[0]["t"] == 0 and all(0 <= k["x"] <= 1 for k in fit) and [k["t"] for k in fit] == sorted(k["t"] for k in fit)
    markers = [{"t_ms": 100_000, "tag": "clip_now"}]
    wins = score.candidates(tr, cuts, markers, tr["duration_ms"])
    print(f"candidates={len(wins)}")
    assert wins
    from hive_core import config
    t = time.time()
    ranked = score.score(wins, tr, cuts, markers, config("scoring_weights"))
    print(f"score {time.time() - t:.1f}s")
    for r in ranked[:3]:
        print(r["start_ms"], r["end_ms"], r["final_score"], r["features"], r["title"])
    assert ranked[0]["final_score"] >= ranked[-1]["final_score"]
