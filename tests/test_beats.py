"""Beat cache: what makes a beat stale, where joins go, and (live, NVENC) that a joined clip equals a full render."""
import copy
import json
import os
import subprocess
import time

import pytest
from test_render import PRESET, kf, make_source

from hive_render import beats, fast

FPS = 30


def clip(**kw):
    """20 s from source frame 3000: a caption group of two words every second, a crop jump at 10 s, one meme at 12 s."""
    groups = [[{"w": f"a{i}", "s": i * 30 + 3, "e": i * 30 + 12}, {"w": f"b{i}", "s": i * 30 + 12, "e": i * 30 + 24}] for i in range(20)]
    c = {"src_id": ["x", 1, 2], "size": [1920, 1080], "fps": FPS, "f0": 3000, "f1": 3600, "n": 600, "chunks": [(3000, 3600)], "groups": groups,
         "reframe": kf([(0, 0.3), (9990, 0.3), (10000, 0.8)]), "rows": [{"kind": "meme", "t": 370, "end": 400, "file": "smug/x.jpg", "tilt": 4}],
         "style": "retro_broadcast", "steps": {"captions": "retro_broadcast"}, "preset": copy.deepcopy(PRESET), "channel_name": "Alian"}
    c.update(kw)
    x = c["reframe"]
    c["crop_x"] = lambda t: next(k["x"] for k in reversed(x) if t * 1000 >= k["t"] - 0.01) * 1000
    return c


def keys(c):
    b = beats.bounds(c)
    return {x + c["chunks"][0][0]: beats.key(c, x, y) for x, y in zip(b, b[1:])}


def test_joins_sit_between_captions_and_cover_the_clip():
    c = clip()
    b = beats.bounds(c)
    assert b[0] == 0 and b[-1] == 600 and b == sorted(set(b)) and 5 <= len(b) <= 9
    assert 300 in b                                                                  # the shot change is the best place in its window
    assert not any(g[0]["s"] < x < g[-1]["e"] for g in c["groups"] for x in b)
    assert beats.bounds(clip(groups=[], rows=[]))[1:-1]                               # nobody speaks: still cut into beats


def test_no_join_inside_broll():
    rows = [{"kind": "broll", "t": 250, "end": 350}]
    assert not any(250 < x < 350 for x in beats.bounds(clip(rows=rows)))


@pytest.mark.parametrize("change", [
    lambda c: c["src_id"].__setitem__(2, 3),                                          # the recording was replaced
    lambda c: c.update(size=[1280, 720]),
    lambda c: c.update(style="devlog_motion"),
    lambda c: c["steps"].update(captions="terminal"),
    lambda c: c["steps"].update(ntsc={"vhs_tape_speed": 1}),
    lambda c: c["preset"]["fast"].update(cq=20),
    lambda c: c["preset"]["fast"].update(codec="hevc_nvenc"),
    lambda c: c["preset"]["captions"].update(size=80),
    lambda c: c.update(channel_name="Other"),
    lambda c: c["rows"].append({"kind": "slam", "t": 0, "end": 10, "text": "NEW KIND"}),        # a step that now runs, runs everywhere
])
def test_whole_clip_inputs_change_every_key(change):
    c = clip()
    before = keys(c)
    change(c)
    after = keys(c)
    assert not set(before.values()) & set(after.values())


def test_code_or_tool_change_makes_everything_stale(monkeypatch):
    before = keys(clip())
    monkeypatch.setattr(beats, "version", lambda: "new code")
    assert not set(before.values()) & set(keys(clip()).values())


@pytest.mark.parametrize("change,frame", [
    (lambda c: c["groups"][7][1].update(w="fixed"), 235),
    (lambda c: c["groups"][7][1].update(e=235), 225),
    (lambda c: c["groups"][7].append({"w": "more", "s": 234, "e": 236}), 235),
    (lambda c: c["rows"][0].update(file="smug/y.jpg"), 380),
    (lambda c: c["rows"][0].update(tilt=-4), 380),
    (lambda c: c["rows"][0].update(end=401), 399),
    (lambda c: c.update(crop_x=lambda t, f=c["crop_x"]: f(t) + 9 * (5 < t < 5.1)), 151),
])
def test_a_local_change_makes_only_its_own_beat_stale(change, frame):
    c = clip()
    cuts, before = beats.bounds(c), keys(c)
    change(c)
    after = {x + 3000: beats.key(c, x, y) for x, y in zip(cuts, cuts[1:])}
    stale = [x - 3000 for x in before if before[x] != after[x]]
    assert stale == [max(x for x in cuts if x <= frame)]


def test_trim_keeps_the_beats_it_does_not_touch():
    whole, d = clip(), 100                                                            # 100 frames off the front
    cut = clip(f0=3000 + d, n=600 - d, chunks=[(3000 + d, 3600)], groups=[[{**w, "s": w["s"] - d, "e": w["e"] - d} for w in g] for g in whole["groups"] if g[0]["s"] >= d],
               rows=[{**r, "t": r["t"] - d, "end": r["end"] - d} for r in whole["rows"]], reframe=[{**k, "t": k["t"] - d * 1000 / FPS} for k in whole["reframe"]])
    a, b = keys(whole), keys(cut)
    assert len(set(b.values()) - set(a.values())) <= 2 and len(set(a.values()) & set(b.values())) >= 4


def test_frames_across_cuts():
    chunks = [(100, 110), (150, 170)]
    assert beats.src_frames(chunks, 5, 15) == [(105, 110), (150, 155)]
    assert [beats.out_frame(chunks, n) for n in (100, 109, 130, 150, 169)] == [0, 9, 10, 10, 29]


def test_prune_drops_the_oldest_and_never_what_is_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(beats, "CACHE", tmp_path)
    monkeypatch.setattr(beats, "LIMIT", 250)
    for i, n in enumerate("abcd"):
        (tmp_path / n).write_bytes(b"x" * 100)
        os.utime(tmp_path / n, (time.time() - 90000 + i,) * 2)
    beats.prune({tmp_path / "a"})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "d"]


def test_groups_are_not_joined_again():
    """A short word is held on screen longer; grouping by those times would pull in the next beat's words."""
    from hive_render import captions
    two = [[{"w": "it", "s": 1000, "e": 1200}], [{"w": "next", "s": 1740, "e": 2000}]]
    assert "NEXT" not in next(x for x in captions.ass([], PRESET, two).splitlines() if x.startswith("Dialogue"))


def test_a_new_meme_picture_makes_its_beat_stale(tmp_path, monkeypatch):
    from hive_render import styles
    (tmp_path / "m.jpg").write_bytes(b"one")
    monkeypatch.setattr(styles, "config", lambda _n: {"tools": {"memes": str(tmp_path)}})
    monkeypatch.setattr(styles, "plan", lambda c: {"title": "", "labels": [], "broll": [], "memes": [{"kind": "meme", "t": 112000, "len": 1000, "file": "m.jpg"}]})
    c = clip(steps={"memes": {}})
    before = styles.rows(c)
    (tmp_path / "m.jpg").write_bytes(b"other")
    after = styles.rows(c)
    assert before and beats.key(clip(rows=before), 300, 450) != beats.key(clip(rows=after), 300, 450)


# ---------------------------------------------------------------- live
def timeline(tmp_path, src, start, end, fix=None):
    from hive_cut import timeline as tl
    words = [{"s": 1500 + i * 400 - start, "e": 1850 + i * 400 - start, "w": f"w{i}", "p": 1} for i in range(40) if start <= 1500 + i * 400 < end]
    for w in words:
        if w["w"] == fix:
            w["w"] = "FIXED"
    crop = [k for k in [(1000, 0.2), (7999, 0.2), (8000, 0.8)] if k[0] >= start] or [(start, 0.2)]
    if crop[0][0] > start:
        crop.insert(0, (start, 0.2))
    return tl.write_otio({"clip_id": "t-1-2", "start_ms": start, "end_ms": end, "title": "T", "tags": []}, {"asset_id": "t", "local_path": str(src), "duration_ms": 20000},
                         kf([(t - start, x) for t, x in crop]), words, tmp_path / f"{start}{fix}.otio")


def psnr(a, b):
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(a), "-i", str(b), "-lavfi", "[0:v][1:v]psnr=stats_file=-", "-an", "-f", "null", "-"], capture_output=True, text=True, check=True).stdout
    return [float(x.split("psnr_avg:")[1].split()[0].replace("inf", "99")) for x in out.splitlines() if "psnr_avg:" in x]


def md5(p, what):
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", what, "-f", "md5", "-"], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def drawn(tmp_path, monkeypatch):
    monkeypatch.setattr(beats, "CACHE", tmp_path / "cache")
    ranges, real = [], beats._encode
    monkeypatch.setattr(beats, "_encode", lambda c, i, v, cuts, *a: (ranges.append((cuts[0], cuts[-1])), real(c, i, v, cuts, *a))[1])
    return ranges


@pytest.mark.live
@pytest.mark.parametrize("edit", ["caption", "trim"])
def test_joined_clip_equals_a_full_render(tmp_path, monkeypatch, drawn, edit):
    src = tmp_path / "src.mkv"
    make_source(src, 20)
    first = fast.render(timeline(tmp_path, src, 1000, 17000), tmp_path / "a.mp4", PRESET)
    assert beats.frames(first) == 480 and drawn == [(0, 480)]
    changed = timeline(tmp_path, src, 1000, 17000, "w20") if edit == "caption" else timeline(tmp_path, src, 4321, 15100)
    drawn.clear()
    joined = fast.render(changed, tmp_path / "b.mp4", PRESET)
    n = beats.frames(joined)
    assert drawn and sum(y - x for x, y in drawn) < n * 0.6                            # most of it came from the cache
    monkeypatch.setattr(beats, "CACHE", tmp_path / "empty")
    full = fast.render(changed, tmp_path / "c.mp4", PRESET)
    assert beats.frames(full) == n and fast.probe(full)["dur_ms"] == fast.probe(joined)["dur_ms"]
    p = psnr(joined, full)
    assert len(p) == n and min(p) > 40                                                 # a caption, crop or frame one step off is far below this
    assert md5(joined, "0:a") == md5(full, "0:a")
    pts = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time,flags", "-of", "json", str(joined)], capture_output=True, text=True).stdout
    pts = [float(x["pts_time"]) for x in json.loads(pts)["packets"]]
    assert all(abs(t - i / 30) < 0.001 for i, t in enumerate(pts))


@pytest.mark.live
@pytest.mark.parametrize("kind", ["ts", "still"])
def test_awkward_recordings_join_exactly(tmp_path, monkeypatch, drawn, kind):
    """A .ts whose clock starts at 3.9 s, and a screen recording that stores nothing while the picture stands still."""
    plain, src = tmp_path / "plain.mkv", tmp_path / ("src.ts" if kind == "ts" else "src.mkv")
    make_source(plain, 20)
    how = ["-c:v", "libx264", "-crf", "12", "-g", "250", "-c:a", "aac", "-output_ts_offset", "2.5"] if kind == "ts" else ["-vf", "select='not(between(n,121,185)+between(n,301,400))'", "-fps_mode", "vfr", "-c:v", "libx264", "-crf", "12", "-c:a", "copy"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(plain), *how, str(src)], check=True)
    fast.render(timeline(tmp_path, src, 1000, 17000), tmp_path / "a.mp4", PRESET)
    for word in ("w9", "w13", "w20", "w30"):
        changed = timeline(tmp_path, src, 1000, 17000, word)
        joined = fast.render(changed, tmp_path / "b.mp4", PRESET)
        with monkeypatch.context() as m:
            m.setattr(beats, "CACHE", tmp_path / f"empty{word}")
            full = fast.render(changed, tmp_path / "c.mp4", PRESET)
        p = psnr(joined, full)
        assert len(p) == 480 and min(p) > 40
    if kind == "ts":                                                                    # and it is the right part of the recording
        monkeypatch.setattr(beats, "CACHE", tmp_path / "plain")
        assert min(psnr(full, fast.render(timeline(tmp_path, plain, 1000, 17000, "w30"), tmp_path / "p.mp4", PRESET))) > 30


@pytest.mark.live
def test_clip_to_the_very_end_of_a_recording_whose_picture_stops_first(tmp_path, drawn):
    src = tmp_path / "src.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=9.1", "-f", "lavfi", "-i", "sine=f=440:d=10.02,volume=0.1", "-c:v", "libx264", "-c:a", "aac", str(src)], check=True)
    out = fast.render(timeline(tmp_path, src, 0, 10023), tmp_path / "a.mp4", PRESET)
    assert beats.frames(out) == 301 and abs(fast.probe(out)["dur_ms"] - 301 * 1000 / 30) < 5


@pytest.mark.live
def test_failed_render_leaves_the_good_file_and_no_half_beat(tmp_path, monkeypatch, drawn):
    src = tmp_path / "src.mkv"
    make_source(src, 20)
    out = fast.render(timeline(tmp_path, src, 1000, 17000), tmp_path / "a.mp4", PRESET)
    good, had = out.read_bytes(), sorted((tmp_path / "cache").iterdir())
    monkeypatch.setattr(beats, "frames", lambda *a: 7)                                  # ffmpeg stopped early
    with pytest.raises(RuntimeError, match="have \\["):
        fast.render(timeline(tmp_path, src, 1000, 17000, "w20"), out, PRESET)
    assert out.read_bytes() == good and sorted((tmp_path / "cache").iterdir()) == had and not list(tmp_path.glob("*.part*"))


def test_a_long_sum_is_not_too_much_for_ffmpeg(tmp_path):
    """A 60 s clip with every pause cut out has over 100 ranges; ffmpeg refuses that many terms in a row."""
    show = fast.add([f"between(n,{2 * i},{2 * i})" for i in range(700)])
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=30:d=50", "-vf", f"select='{show}'", "-fps_mode", "passthrough", "-c:v", "rawvideo", "-f", "framecrc", "-"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-300:]
    assert len([x for x in r.stdout.splitlines() if not x.startswith("#")]) == 700
