"""One check per defect found in the Claude Opus review and the first real run."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from hive_cut.transcribe import join_words
from hive_distribute import copywriter, postiz, review
from hive_ingest import ObsMarkers
from hive_pulse import collect


def test_split_number_is_one_word():
    w = [NS(word=" $111", start=1, end=1.4, probability=1), NS(word=",000", start=1.4, end=1.8, probability=1), NS(word=" a", start=2, end=2.1, probability=1)]
    assert [x["w"] for x in join_words(w)] == ["$111,000", "a"]


def test_obsidian_block_list_frontmatter():
    assert review.frontmatter("---\nstatus: approved\nclips:\n  - a-1-2\n  - b-1-2\n---\n")["clips"] == ["a-1-2", "b-1-2"]


def test_other_waiting_notes_reserve_their_slots(tmp_path):
    (tmp_path / "a.md").write_text("---\nstatus: pending\n---\n- [x] c-1-2:youtube\nwhen: 2026-12-23 12:00\n- [ ] c-1-2:tumblr\nwhen: 2026-12-23 20:00\n")
    (tmp_path / "b.md").write_text("---\nstatus: scheduled\n---\n- [x] c-1-2:bluesky\nwhen: 2026-12-23 12:00\n")
    assert review._reserved(tmp_path, timezone.utc) == {"youtube": [datetime(2026, 12, 23, 12, tzinfo=timezone.utc)]}


def test_rejection_inside_exception_group_is_definite(monkeypatch):
    def boom(coro):
        coro.close()
        raise ExceptionGroup("tg", [ExceptionGroup("tg", [postiz.PostizError("rejected")])])
    monkeypatch.setattr(postiz.asyncio, "run", boom)
    for fn in (lambda: postiz.call("x"), postiz.tools):
        with pytest.raises(postiz.PostizError) as e:
            fn()
        assert not isinstance(e.value, postiz.Uncertain)


def test_postiz_error_state_is_never_retryable():
    ran = []
    class Con:
        def execute(self, q, a=None): ran.append(q); return self
        def fetchall(self): return [{"post_id": 1, "postiz_post_id": "p", "scheduled_at": None}]
    collect.reconcile(Con(), datetime.now(timezone.utc), lambda *a, **k: {"posts": [{"id": "p", "state": "ERROR"}]})
    assert "'uncertain'" in ran[-1]


def test_label_is_stripped():
    assert copywriter.fit("tiktok", None, "Hook: Too big to buy?", [])["body"] == "Too big to buy?"


@pytest.mark.parametrize("duration,kept", [(90_000, 1), (5_000, 0)])
def test_reconnect_keeps_markers_only_for_the_same_recording(monkeypatch, tmp_path, duration, kept):
    import sys
    client = lambda **k: NS(callback=NS(register=lambda f: None), get_record_status=lambda: NS(output_active=True, output_duration=duration))
    monkeypatch.setitem(sys.modules, "obsws_python", NS(ReqClient=client, EventClient=client))
    (tmp_path / "c.json").write_text("{}")
    o = ObsMarkers(config_path=tmp_path / "c.json")
    o.recording, o.markers = True, [{"t_ms": 60_000, "tag": "clip_now"}]
    o.start()
    assert len(o.markers) == kept


@pytest.mark.parametrize("words", [[], [{"s": 1000 + 500 * i, "e": 1400 + 500 * i, "w": "word.", "p": 1} for i in range(60)]])
def test_clip_now_always_covers_the_pressed_moment(words):
    from hive_cut import score
    tr = {"words": words, "silences": [], "energy": [0.0] * 400}
    m = [{"t_ms": 120_000, "tag": "clip_now"}]
    ranked = score.score(score.candidates(tr, [], m, 200_000), tr, [], m, {"weights": {"marker": 1}, "tag_bias": {}}, llm_cache={"1000-30900": {"hook": 0, "title": "x", "platform_fit": {}}})
    hit = next(r for r in ranked if r["start_ms"] <= 120_000 <= r["end_ms"])
    assert "clip_now" in hit["tags"] and hit["features"]["marker"] == 1


def test_two_quick_presses_both_covered():
    from hive_cut import score
    tr = {"words": [], "silences": [], "energy": [0.0] * 400}
    w = score.candidates(tr, [], [{"t_ms": t, "tag": "clip_now"} for t in (80_000, 80_500, 100_000)], 200_000)
    assert [(x["start_ms"], x["end_ms"]) for x in w] == [(35_000, 80_000), (55_000, 100_000)]


@pytest.mark.parametrize("open_project,quits", [("hive_x", True), ("Ians film", False)])
def test_resolve_failure_surfaces_and_a_persons_session_survives(monkeypatch, open_project, quits):
    from hive_cut import timeline
    from hive_render import studio
    did = []
    pm = NS(GetCurrentProject=lambda: NS(GetName=lambda: open_project), CloseProject=lambda p: None, DeleteProject=lambda n: None)
    monkeypatch.setattr(studio, "_running", lambda: False)
    monkeypatch.setattr(studio.subprocess, "Popen", lambda *a, **k: NS(wait=lambda t: did.append("wait"), pid=0))
    monkeypatch.setattr(studio, "_connect", lambda p: NS(GetProjectManager=lambda: pm, Quit=lambda: did.append("quit")))
    monkeypatch.setattr(timeline, "read_otio", lambda p: {})
    monkeypatch.setattr(studio, "_resolve_render", lambda *a: (_ for _ in ()).throw(RuntimeError("render failed")))
    with pytest.raises(RuntimeError, match="render failed"):
        studio.render("x", "y", {"studio": {}})
    assert did == (["quit", "wait"] if quits else [])
