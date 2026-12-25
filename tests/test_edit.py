"""Trim page: who may use it, what it refuses, and that a changed clip never rides on an old approval."""
import json
import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient
from test_distribute import FakeCon, FakePostiz, approve, env, note        # noqa: F401  (env is a fixture)

import hive_core
import hive_distribute as dist
import hive_edit
from hive_cut import timeline
from hive_distribute import review
from hive_ingest import ObsMarkers, marker_app

ID, ME = "a1-10000-40000", {"origin": "http://127.0.0.1:8797"}
W = lambda s, w: {"s": s, "e": s + 300, "w": w, "p": 1}        # noqa: E731


@pytest.fixture
def web(tmp_path, monkeypatch):
    con = FakeCon()
    for col in ("start_ms integer", "end_ms integer", "otio_path text", "transcript text", "render_style text", "created_at text"):
        con.execute(f"alter table clips add column {col}")
    con.execute("alter table media_assets add column local_path text")
    con.execute("alter table media_assets add column duration_ms integer")
    src, mp4 = tmp_path / "rec.mkv", tmp_path / "c.mp4"
    src.write_bytes(b"x"), mp4.write_bytes(b"old")
    otio = timeline.write_otio({"clip_id": ID, "start_ms": 10000, "end_ms": 40000, "title": "T", "tags": []}, {"asset_id": "a1", "local_path": str(src), "duration_ms": 60000, "fps": 30},
                               [{"t": 0, "x": 0.2}, {"t": 10000, "x": 0.4}, {"t": 10001, "x": 0.8}], [W(1000, "corrected"), W(20000, "late")], tmp_path / "c.otio")
    con.execute("insert into media_assets values ('a1','alian_myr5',%s,60000)", (str(src),))
    con.execute("insert into clips (clip_id, asset_id, render_path, render_lane, title, status, start_ms, end_ms, otio_path) values (%s,'a1',%s,'fast','T','pending',10000,40000,%s)", (ID, str(mp4), otio))
    monkeypatch.setattr(hive_core, "VAULT_QUEUE", tmp_path / "queue")
    monkeypatch.setattr(hive_edit, "WORK", tmp_path)
    db = con.db
    monkeypatch.setattr(hive_edit, "connect", lambda: type("C", (), {"__enter__": lambda s: con, "__exit__": lambda s, *a: None})())
    con.db = sqlite3.connect(":memory:", check_same_thread=False)
    con.db.row_factory = db.row_factory
    db.commit(), db.backup(con.db)
    ran = []
    monkeypatch.setattr(hive_edit, "_work", lambda *a: ran.append(a))
    hive_edit.jobs.clear()
    c = TestClient(marker_app(ObsMarkers()), base_url="http://127.0.0.1:8797")
    c.con, c.ran, c.dir = con, ran, tmp_path
    return c


def post(c, start=12000, end=38000, clip=ID, headers=ME):
    return c.post(f"/edit/{clip}", json={"start_ms": start, "end_ms": end}, headers=headers)


def test_page_opens_and_saves(web):
    assert "Save and render" in web.get(f"/edit/{ID}").text
    d = web.get(f"/edit/{ID}/data").json()
    assert (d["start"], d["end"], d["lo"], d["hi"], d["locked"]) == (10000, 40000, 0, 60000, None) and d["words"][0] == [11000, 11300, "corrected"]
    assert post(web).status_code == 200 and web.ran == [(ID, 12000, 38000)]
    assert post(web).status_code == 409                                                # one render of a clip at a time


@pytest.mark.parametrize("headers", [{"origin": "http://evil.example"}, {"origin": "null"}, {}, {**ME, "sec-fetch-site": "cross-site"}, {**ME, "host": "evil.example"},
                                     {"origin": "http://evil.example", "host": "evil.example"}, {"origin": "http://127.0.0.1:9999"}])
def test_foreign_pages_cannot_save(web, headers):
    assert post(web, headers=headers).status_code == 403 and not web.ran


def test_foreign_pages_cannot_read_and_markers_stay_closed_to_browsers(web):
    assert web.get(f"/edit/{ID}/data", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert web.get(f"/edit/{ID}/data", headers={"host": "evil.example"}).status_code == 403
    assert web.get("/marker/x", headers=ME).status_code == 403
    assert web.get("/marker/x", headers={"sec-fetch-site": "same-origin"}).status_code == 403
    assert web.get(f"/edit/{ID}").headers["content-security-policy"].endswith("frame-ancestors 'none'")


@pytest.mark.parametrize("bad", ["zz-1-2", "..%2F..%2Fsecret", "a1-10000-40000'--", "C:%5Cx", "A1-10000-40000"])
def test_only_known_clip_ids(web, bad):
    assert post(web, clip=bad).status_code in (404, 405) and web.get(f"/edit/{bad}/data").status_code == 404 and web.get(f"/edit/{bad}/clip.mp4").status_code == 404
    assert not web.ran


@pytest.mark.parametrize("start,end", [(-1, 20000), (12000, 60001), (30000, 20000), (12000, 13000)])
def test_range_must_fit_the_recording(web, start, end):
    r = post(web, start, end)
    assert r.status_code == 400 and r.json()["error"] and not web.ran


@pytest.mark.parametrize("body", [b"", b"[]", b'{"start_ms":"1","end_ms":2}', b'{"start_ms":true,"end_ms":20000}', b'{"start_ms":1.5,"end_ms":20000}'])
def test_junk_is_refused(web, body):
    assert web.post(f"/edit/{ID}", content=body, headers=ME).status_code == 400 and not web.ran


def test_recording_only_in_the_offered_windows(web):
    assert web.get(f"/edit/{ID}/recording.mp4?lo=1&hi=2").status_code == 400


@pytest.mark.parametrize("how", ["approved", "scheduled", "posted", "ticked"])
def test_approved_clip_is_refused_and_the_page_says_why(web, how, monkeypatch):
    import hive_render
    if how == "posted":
        web.con.execute("insert into published_posts (clip_id, platform, status) values (%s,'youtube','submitting')", (ID,))
    elif how == "ticked":
        (web.dir / "queue").mkdir()
        (web.dir / "queue/n.md").write_text(f"---\nstatus: approved\n---\n- [x] {ID}:youtube\n", "utf-8")
    else:
        web.con.execute("update clips set status = %s", (how,))
    why = {"posted": "already sent to youtube", "ticked": "approved in the review note n.md"}.get(how, how)
    r = post(web)
    assert r.status_code == 409 and why in r.json()["error"] and why in web.get(f"/edit/{ID}/data").json()["locked"] and not web.ran
    with pytest.raises(ValueError, match="would change what was approved"):
        hive_render.render(web.con, ID)


# ---------------------------------------------------------------- the edit
ASSET = {"asset_id": "a1", "duration_ms": 60000, "local_path": "rec.mkv"}


def test_trim_keeps_corrected_words_and_crop(web):
    row = hive_edit.trim(web.dir / "c.otio", web.dir / "n.otio", 15000, 35000, ASSET)
    tl = timeline.read_otio(web.dir / "n.otio")
    assert tl["source_range_ms"] == [15000, 35000] and [(w["s"], w["w"]) for w in tl["words"]] == [(15000, "late")] and row["transcript"] == "late"
    assert tl["reframe"][0] == {"t": 0, "x": pytest.approx(0.3)} and tl["reframe"][1]["t"] == 5000        # half way through the slide


def test_longer_clip_takes_words_from_the_transcript(web, monkeypatch):
    from hive_cut import visual
    (web.dir / "work/a1").mkdir(parents=True)
    (web.dir / "work/a1/transcript.json").write_text(json.dumps({"words": [W(6000, "before"), W(11000, "misheard"), W(30000, "late"), W(41000, "after"), W(50000, "outside")]}), "utf-8")
    monkeypatch.setattr(visual, "reframe", lambda p, a, b, cuts: [{"t": 0, "x": 0.5}])
    hive_edit.trim(web.dir / "c.otio", web.dir / "n.otio", 5000, 45000, ASSET)
    tl = timeline.read_otio(web.dir / "n.otio")
    assert [(w["s"], w["w"]) for w in tl["words"]] == [(1000, "before"), (6000, "corrected"), (25000, "late"), (36000, "after")]
    assert [k["t"] for k in tl["reframe"]] == [0, 5000, 15000, 15001, 34999, 35000]
    with pytest.raises(hive_edit.Refused):
        hive_edit.trim(web.dir / "c.otio", web.dir / "n.otio", 5000, 60001, ASSET)


@pytest.mark.parametrize("ending", ["ok", "render fails", "approved meanwhile", "row fails", "thumbnail is open"])
def test_old_clip_survives_until_the_new_one_is_good(web, monkeypatch, ending):
    import hive_render
    from hive_render import fast
    before = (web.dir / "c.otio").read_bytes()

    def draw(otio, out, *a):
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"new")
        if ending == "render fails":
            raise RuntimeError("no")
        if ending == "approved meanwhile":
            web.con.execute("update clips set status = 'scheduled'")
    monkeypatch.setattr(fast, "render", draw)
    monkeypatch.setattr(hive_render, "OUT", web.dir / "out")
    monkeypatch.setattr(hive_render.subprocess, "run", lambda a, **k: open(a[-1], "wb").close())
    (web.dir / "out/a1").mkdir(parents=True)
    mp4 = web.dir / f"out/a1/{ID}.mp4"
    mp4.write_bytes(b"old")
    if ending == "row fails":
        real = web.con.execute
        monkeypatch.setattr(web.con, "execute", lambda q, *a: (_ for _ in ()).throw(RuntimeError("database gone")) if q.startswith("update clips set render_path") else real(q, *a))
    if ending == "thumbnail is open":
        swap = hive_render._swap
        monkeypatch.setattr(hive_render, "_swap", lambda a, b: (_ for _ in ()).throw(RuntimeError("open")) if str(b).endswith(".jpg") else swap(a, b))
    if ending in ("ok", "thumbnail is open"):
        row = hive_edit.save(web.con, ID, 12000, 38000)
        assert (row["start_ms"], row["end_ms"], row["status"]) == (12000, 38000, "pending") and mp4.read_bytes() == b"new"
        assert timeline.read_otio(web.dir / "c.otio")["clip"]["start_ms"] == 12000
    else:
        with pytest.raises((RuntimeError, ValueError)):
            hive_edit.save(web.con, ID, 12000, 38000)
        assert mp4.read_bytes() == b"old" and (web.dir / "c.otio").read_bytes() == before
        assert web.con.execute("select start_ms from clips").fetchone()["start_ms"] == 10000
    assert {p.name for p in mp4.parent.iterdir()} <= {mp4.name, f"{ID}.jpg"} and not list(web.dir.glob("*.edit.otio")) and not list(web.dir.glob("*.old"))


# ---------------------------------------------------------------- the review note
def test_changed_clip_never_rides_on_an_old_tick(env, monkeypatch):       # noqa: F811
    con, clip, tmp = env
    fp, p = FakePostiz(monkeypatch), note(env)
    assert f"{review.EDIT_URL}a1-0-30000" in p.read_text("utf-8")
    approve(p)
    (tmp / "c1.mp4").write_bytes(b"other picture")
    out = dist.distribute(con, p)
    assert not fp.calls and len(out["failed"]) == 4 and "changed after this note" in out["errors"][0]


def test_change_during_upload_is_caught(env, monkeypatch):       # noqa: F811
    from hive_distribute import postiz
    con, clip, tmp = env
    fp, p = FakePostiz(monkeypatch), note(env)
    monkeypatch.setattr(postiz, "upload", lambda path: (open(path, "wb").write(b"swapped"), {"path": "u"})[1])
    approve(p)
    assert not dist.distribute(con, p)["scheduled"] and not fp.calls


def test_rerender_clears_ticks_and_a_new_tick_counts(env, monkeypatch):       # noqa: F811
    con, clip, tmp = env
    fp, p = FakePostiz(monkeypatch), note(env)
    p.write_text(p.read_text("utf-8").replace("Body mastodon", "My own words"), "utf-8")
    (tmp / "c1.mp4").write_bytes(b"new")
    assert review.changed("a1-0-30000", tmp / "c1.mp4") == [p]
    text = p.read_text("utf-8")
    assert "- [x]" not in text and "My own words" in text and text.count("Version: ") == 1 and "Changed 20" in text
    assert review.changed("a1-0-30000", tmp / "c1.mp4") == []                          # same file: nothing to say twice
    approve(p)
    assert dist.distribute(con, p)["scheduled"] == []
    p.write_text(p.read_text("utf-8").replace("status: scheduled", "status: approved").replace("- [ ] a1-0-30000:mastodon", "- [x] a1-0-30000:mastodon"), "utf-8")
    assert dist.distribute(con, p)["scheduled"] == ["a1-0-30000:mastodon"] and "My own words" in fp.calls[0][2]


@pytest.mark.parametrize("day,ok", [("2020-01-01", False), (date.today().isoformat(), False), ("2099-01-01", True)])
def test_note_from_before_versions(env, monkeypatch, day, ok):       # noqa: F811
    con, clip, tmp = env
    FakePostiz(monkeypatch)
    p = note(env)
    lines = [x for x in p.read_text("utf-8").splitlines() if not x.startswith("Version: ")]
    p.write_text("\n".join(lines).replace("day: 2026-12-23", f"day: {day}"), "utf-8")
    approve(p)
    assert bool(dist.distribute(con, p)["scheduled"]) == ok


@pytest.mark.parametrize("no_file_line", [False, True])
def test_rerender_keeps_the_owners_own_lines(env, monkeypatch, no_file_line):       # noqa: F811
    con, clip, tmp = env
    FakePostiz(monkeypatch)
    p = note(env)
    lines = p.read_text("utf-8").splitlines()
    at = next(i for i, x in enumerate(lines) if x.startswith("Score: "))
    lines[at:at] = ["Changed my mind: keep for Friday"]
    p.write_text("\n".join(x for x in lines if not (no_file_line and x.startswith("File: "))), "utf-8")
    for body in (b"new", b"newer"):
        (tmp / "c1.mp4").write_bytes(body)
        assert review.changed("a1-0-30000", tmp / "c1.mp4") == [p]
    text = p.read_text("utf-8")
    assert "Changed my mind: keep for Friday" in text and text.count("after this note was written") == 1
    assert text.count("Version: ") == 1 and f"Version: {review.version(tmp / 'c1.mp4')}" in text


def test_a_save_in_obsidian_at_the_same_moment_is_not_lost(env, monkeypatch):       # noqa: F811
    con, clip, tmp = env
    FakePostiz(monkeypatch)
    p, real, saves = note(env), review.Path.write_text, []

    def write(self, *a, **k):
        if self.suffix == ".tmp" and not saves:
            saves.append(1)
            real(p, p.read_text("utf-8").replace("Body mastodon", "Saved just now"), "utf-8")
        return real(self, *a, **k)
    monkeypatch.setattr(review.Path, "write_text", write)
    (tmp / "c1.mp4").write_bytes(b"new")
    assert review.changed("a1-0-30000", tmp / "c1.mp4") == [p]
    assert "Saved just now" in p.read_text("utf-8") and "- [x]" not in p.read_text("utf-8") and not list(p.parent.glob("*.tmp"))
