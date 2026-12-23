"""Render lane tests. Default run: pure Python only. `-m live` renders for real (NVENC; the studio test starts DaVinci Resolve)."""
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from hive_render import captions, fast, studio

PRESET = yaml.safe_load((Path(__file__).parents[1] / "config" / "render_presets.yaml").read_text("utf-8"))


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def W(s, e, w):
    return {"s": s, "e": e, "w": w, "p": 0.9}


# ---------------------------------------------------------------- captions
def events(text):
    return [ln for ln in text.splitlines() if ln.startswith("Dialogue:")]


def plain(line):
    return re.sub(r"\{\\c&H[0-9A-F]{8}&\}", "", line.split(",", 9)[9])


def test_ass_header_and_style():
    out = captions.ass([W(0, 300, "hi")], PRESET)
    assert "PlayResX: 1080" in out and "PlayResY: 1920" in out
    assert "Style: Default,Arial Black,84," in out and ",2,60,60,420,1" in out       # alignment 2, bottom_margin 420


def test_ass_groups_highlight_and_uppercase():
    words = [W(0, 300, "one"), W(300, 600, "two"), W(600, 900, "three"), W(900, 1200, "four"), W(1200, 1500, "five")]
    ev = events(captions.ass(words, PRESET))
    assert len(ev) == 5                                  # one event per word
    assert "{\\c&H0000D4FF&}ONE{\\c&H00FFFFFF&} TWO THREE FOUR" in ev[0]       # #FFD400 -> BGR 00D4FF, only the active word
    assert "ONE {\\c&H0000D4FF&}TWO" in ev[1]
    assert ev[0].split(",")[1:3] == ["0:00:00.00", "0:00:00.30"]
    assert "{\\c&H0000D4FF&}FIVE" in ev[4] and ev[4].count("\\c&H0000D4FF&") == 1      # max_words=4: 5th word starts a new group
    assert "FIVE" not in ev[3]


def test_ass_breaks_on_gap_and_sentence_end():
    ev = [plain(e) for e in events(captions.ass([W(0, 300, "a"), W(1000, 1300, "b"), W(1300, 1600, "c."), W(1600, 1900, "d")], PRESET))]
    assert ev == ["A", "B C.", "B C.", "D"]           # 700 ms gap splits a|b; the sentence end splits c.|d


def test_ass_escapes_override_characters():
    out = captions.ass([W(0, 300, "{\\an8}x"), W(300, 600, "a}b")], PRESET)
    text = events(out)[0].split(",", 9)[9]
    assert "\\{AN8\\}X" in text and "A\\}B" in text
    assert not re.search(r"(?<!\\)\{(?!\\c)", text)      # every literal brace is escaped; the only raw ones open our \c tags


def test_ass_empty_and_blank_words():
    assert events(captions.ass([], PRESET)) == []
    assert events(captions.ass([W(0, 100, "  ")], PRESET)) == []


# ---------------------------------------------------------------- crop expression
def x_at(expr, t):
    return eval(expr, {"gte": lambda a, b: float(a >= b), "lt": lambda a, b: float(a < b), "t": t})


def kf(points):
    return [{"t": t, "x": x} for t, x in points]


def test_crop_expr_pans_linearly_and_clamps():
    r = kf([(0, 0.5), (1000, 0.5), (2000, 0.7), (3000, 0.8)])          # 1920 wide, crop 606: centre 0.5 -> x=657
    e = fast.crop_x_expr(r, 1920, 606)
    assert x_at(e, 0.5) == pytest.approx(657, abs=2)
    assert x_at(e, 1.5) == pytest.approx(0.6 * 1920 - 303, abs=2)
    assert x_at(e, 3.0) == pytest.approx(0.8 * 1920 - 303, abs=2)
    assert x_at(e, 99) == pytest.approx(0.8 * 1920 - 303, abs=2)       # holds after the last keyframe
    assert x_at(fast.crop_x_expr(kf([(0, 0.0), (1000, 1.0)]), 1920, 606), 0.0) == 0   # clamped to the frame
    assert x_at(fast.crop_x_expr(kf([(0, 0.0), (1000, 1.0)]), 1920, 606), 1.0) == 1920 - 606


def test_crop_expr_keeps_hard_jump():
    r = kf([(i * 250, 0.3) for i in range(8)] + [(i * 250, 0.8) for i in range(8, 16)])
    e = fast.crop_x_expr(r, 1920, 606)
    assert x_at(e, 1.99) == pytest.approx(0.3 * 1920 - 303, abs=1)     # still the old shot right before the cut
    assert x_at(e, 2.0) == pytest.approx(0.8 * 1920 - 303, abs=1)      # new shot from its first keyframe, no pan between
    assert len(fast.shots(r)) == 2


def test_crop_expr_short_for_60s_at_4fps():
    import math
    r = kf([(i * 250, 0.5 + 0.2 * math.sin(i / 20) + (0.25 if i // 80 % 2 else 0)) for i in range(240)])
    e = fast.crop_x_expr(r, 1920, 606)
    assert len(e) < 12000                                              # a few KB, no nesting
    assert e.count("(") < 1000 and "if(" not in e
    for i in range(0, 240, 7):                                         # simplification never strays more than a few px
        assert abs(x_at(e, i / 4) - min(max(r[i]["x"] * 1920 - 303, 0), 1920 - 606)) < 40 or i % 80 == 0


# ---------------------------------------------------------------- studio guard
def test_studio_refuses_when_resolve_is_running(tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "_running", lambda: True)
    monkeypatch.setattr(studio.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start Resolve"))
    with pytest.raises(RuntimeError, match="already running"):
        studio.render(tmp_path / "x.otio", tmp_path / "o.mp4", PRESET)


# ---------------------------------------------------------------- live
def make_source(path, seconds=8):
    """640x720 red | 640x720 blue, 30 fps, quiet sine (about -29 LUFS) so loudnorm has real work to do."""
    ffmpeg("-f", "lavfi", "-i", f"color=red:s=640x720:r=30:d={seconds}", "-f", "lavfi", "-i", f"color=blue:s=640x720:r=30:d={seconds}",
           "-f", "lavfi", "-i", f"sine=f=440:d={seconds},volume=0.06,aformat=channel_layouts=stereo",
           "-filter_complex", "[0][1]hstack,format=yuv420p[v]", "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-c:a", "aac", str(path))


def make_otio(tmp_path, src, start=1000, end=7000):
    from hive_cut import timeline
    words = [W(500 + i * 400, 850 + i * 400, f"w{i}") for i in range(12)]
    reframe = kf([(i * 250, 0.2) for i in range(12)] + [(i * 250, 0.8) for i in range(12, 24)])      # hard jump at 3 s
    clip = {"clip_id": "t-1000-7000", "start_ms": start, "end_ms": end, "title": "T", "tags": []}
    asset = {"asset_id": "t", "local_path": str(src), "duration_ms": 8000}
    return timeline.write_otio(clip, asset, reframe, words, tmp_path / "c.otio")


def probe_loudness(path):
    err = subprocess.run(["ffmpeg", "-nostats", "-i", str(path), "-vn", "-af", "ebur128", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])


def pixel(path, t, x, y):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-vf", f"crop=2:2:{x}:{y},format=rgb24",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return tuple(raw[:3])


def check_output(out, seconds=6.0):
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height,pix_fmt:format=duration",
                                      "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"], v["pix_fmt"]) == (1080, 1920, "yuv420p")
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert float(info["format"]["duration"]) == pytest.approx(seconds, abs=0.15)
    assert probe_loudness(out) == pytest.approx(-14, abs=1.0)


@pytest.mark.live
def test_fast_render_crops_jumps_and_normalises(tmp_path):
    src = tmp_path / "src.mkv"
    make_source(src)
    out = fast.render(make_otio(tmp_path, src), tmp_path / "out" / "o.mp4", PRESET)
    check_output(out)
    assert not list((tmp_path / "out").glob("*.part.mp4"))
    r, g, b = pixel(out, 1.0, 540, 600)
    assert r > 200 and b < 60                                          # before the jump: red side
    r, g, b = pixel(out, 4.0, 540, 600)
    assert b > 200 and r < 60                                          # after: blue side


@pytest.mark.live
def test_render_updates_clip_row(tmp_path, monkeypatch):
    import hive_render
    src = tmp_path / "src.mkv"
    make_source(src)
    otio = make_otio(tmp_path, src)
    monkeypatch.setattr(hive_render, "OUT", tmp_path / "out")

    class Con:
        def __init__(self):
            self.sql = []

        def execute(self, sql, args=()):
            self.sql.append((sql, args))
            row = {"asset_id": "t", "otio_path": otio, "status": "candidate", "tags": [], "channel": "alian_myr5"} if sql.startswith("select") else {"clip_id": args[-1], "render_path": args[0], "status": "rendered"}
            return type("R", (), {"fetchone": lambda s: row})()

    con = Con()
    row = hive_render.render(con, "t-1000-7000")
    assert row["status"] == "rendered" and Path(row["render_path"]).is_file()
    assert Path(row["render_path"]).with_suffix(".jpg").is_file()
    assert "render_lane" in con.sql[-1][0] and con.sql[-1][1][1] == "fast"
    with pytest.raises(ValueError):
        hive_render.render(con, "t-1000-7000", lane="turbo")


@pytest.mark.live
def test_studio_render_and_cleanup(tmp_path):
    if studio._running():
        pytest.skip("Resolve is running; the studio lane refuses to touch it")
    src = tmp_path / "src.mkv"
    make_source(src)
    out = studio.render(make_otio(tmp_path, src), tmp_path / "o.mp4", PRESET)
    check_output(out)
    assert not studio._running()                                       # the Resolve we started is gone
