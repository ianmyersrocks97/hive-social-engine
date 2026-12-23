"""Style presets: routing, time maths and config sanity. `-m live` renders every style on generated footage."""
import pytest

from hive_core import LLMError, config
from hive_render import memes, styles

W = lambda s, e, w: {"s": s, "e": e, "w": w, "p": 0.9}


def test_route_marker_beats_channel_beats_fast():
    ch = {"style": "devlog_motion"}
    assert styles.route(["pacing:fast", "style:horror_teaser"], ch) == "horror_teaser"
    assert styles.route(["style:no_such_look"], ch) == "devlog_motion"          # a typo on a button never breaks a render
    assert styles.route(["style:studio"], ch) == "studio"
    assert styles.route([], {}) == "fast"


def test_config_names_only_real_steps_and_assets():
    cfg, steps = config("styles"), {n for n, _ in styles.STEPS}
    for name, s in cfg["styles"].items():
        assert set(s) <= steps, name
        assert (styles.ASSETS / f"{s['captions']}.css").is_file()
    for ch in config("channels")["channels"].values():
        assert ch["style"] in {*cfg["styles"], *styles.LANES}


def test_remap_closes_the_gaps():
    words = [W(0, 400, "a"), W(1500, 1900, "b"), W(3000, 3400, "c")]
    got = styles.remap(words, [(0, 500), (1400, 2000), (2900, 3500)])
    assert [(w["s"], w["e"]) for w in got] == [(0, 400), (600, 1000), (1200, 1600)]


def test_caption_groups_fit_the_frame():
    words = [W(i * 300, i * 300 + 280, w) for i, w in enumerate("forgotten classic a worldwide artist".split())]
    got = [" ".join(w["w"] for w in g) for g in styles.fit_groups(words)]
    assert " ".join(got) == "forgotten classic a worldwide artist" and all(len(g) <= 20 for g in got)


def test_insert_times_leave_hook_and_end_clean():
    words = [W(i * 400, i * 400 + 300, "x") for i in range(75)]
    at = styles.insert_times(30000, words, 3, 1600)
    assert len(at) == 3 and at[0] >= 3000 and at[-1] + 1600 <= 28000
    assert all(b - a >= 2600 for a, b in zip(at, at[1:]))
    assert styles.insert_times(6000, words, 3, 1600) == []                       # too short for b-roll


def test_beats_drop_cues_that_were_never_said(monkeypatch):
    words = [W(0, 300, "First"), W(300, 600, "mix"), W(600, 900, "the"), W(900, 1200, "paste."), W(1200, 1500, "Then"), W(1500, 1800, "wait")]
    monkeypatch.setattr(styles, "chat_json", lambda *a, **k: {"title": "Paste", "items": [
        {"text": "Mix", "cue": "mix the paste"}, {"text": "Invented", "cue": "buy it now"}, {"text": "Wait", "cue": "then wait"}]})
    assert styles.beats(words, 4, "steps") == ("Paste", [{"text": "Mix", "t": 300}, {"text": "Wait", "t": 1200}])

    def down(*a, **k):
        raise LLMError("off")
    monkeypatch.setattr(styles, "chat_json", down)
    assert styles.beats(words, 4, "steps") == ("", [])


MEME = lambda emotion, vec: {"name": emotion, "emotion": emotion, "use": "x", "vec": vec}


def test_meme_rank_prefers_meaning_then_variety():
    bank = {"a": MEME("smug", [1, 0]), "b": MEME("smug", [0.99, 0.14]), "c": MEME("anger", [0, 1])}
    assert memes.rank({"emotion": "smug"}, [1, 0], bank, {}) == ["a", "b", "c"]
    assert memes.rank({"emotion": "smug"}, [1, 0], bank, {"a": 2})[0] == "b"


def test_meme_plan_lands_on_spoken_words_without_overlap(monkeypatch):
    words = [W(i * 500, i * 500 + 400, f"w{i}") for i in range(24)]
    asked = iter([{"moments": [{"cue": "w5 w6", "emotion": "smug", "joke": "j"}, {"cue": "w7", "emotion": "smug", "joke": "j"}, {"cue": "never said", "emotion": "smug", "joke": "j"}],
                   "emoji": [{"cue": "w1", "emoji": "home \U0001f3e0\U0001f4e2"}, {"cue": "w2", "emoji": "<b>"}], "slams": [{"cue": "w12"}, {"cue": "nope"}]},
                  {"picks": [{"moment": 0, "pick": 0, "fit": 9}, {"moment": 1, "pick": 1, "fit": 8}, {"moment": 7, "pick": 0, "fit": 9}]}])
    monkeypatch.setattr(memes, "chat_json", lambda *a, **k: next(asked))
    monkeypatch.setattr(memes, "embed", lambda t, *a: [[1, 0]] * len(t))
    got = memes.plan(words, 12000, {"memes": 3, "emoji": 2, "slams": 2, "hold_ms": 1500}, {"a": MEME("smug", [1, 0]), "b": MEME("smug", [1, 0.1])}, {})
    assert [(e["kind"], e["t"]) for e in got] == [("emoji", 500), ("meme", 3000), ("slam", 6000)]
    assert got[0]["text"] == "\U0001f3e0"                                            # words and extra emoji are dropped


@pytest.mark.live
@pytest.mark.parametrize("style", list(config("styles")["styles"]))
def test_every_style_renders(tmp_path, monkeypatch, style):
    from test_render import PRESET, check_output, ffmpeg, make_otio, make_source
    from hive_render import broll
    src = tmp_path / "src.mkv"
    make_source(src)
    (tmp_path / "pool/haunt_ar").mkdir(parents=True)
    ffmpeg("-f", "lavfi", "-i", "color=green:s=320x576:r=24:d=4", str(tmp_path / "pool/haunt_ar/a.mp4"))
    monkeypatch.setattr(broll, "POOL", tmp_path / "pool")
    monkeypatch.setattr(styles, "chat_json", lambda *a, **k: {"title": "T", "items": [{"text": "One", "cue": "w1 w2"}, {"text": "Two", "cue": "w6 w7"}]})
    monkeypatch.setattr(memes, "index", lambda root: {})
    monkeypatch.setattr(memes, "USED", tmp_path / "used.json")
    monkeypatch.setattr(memes, "plan", lambda *a: [{"kind": "slam", "t": 2000, "end": 2700, "text": "BOOM"}, {"kind": "emoji", "t": 3000, "end": 4000, "text": "\U0001f3e0"}])
    out = styles.render(make_otio(tmp_path, src), tmp_path / "o.mp4", PRESET, style, "haunt_ar")
    check_output(out)
