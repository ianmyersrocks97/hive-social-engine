import hashlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import hive_ingest as ing
from hive_ingest import archive as arc


class FakeCon:
    """sqlite stand-in for the psycopg connection: same %s SQL, dict rows."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = lambda c, r: {d[0]: v for d, v in zip(c.description, r)}
        self.db.executescript("""
            create table media_assets (asset_id text primary key, sha256 text not null unique, channel text not null,
              source_name text not null, duration_ms int not null, local_path text, cloud_uri text,
              markers text not null default '[]', status text not null default 'new', error text);
            create table clips (clip_id text primary key, asset_id text, status text not null default 'candidate');""")
        self.lock = threading.Lock()

    def execute(self, sql, params=()):
        with self.lock:
            return self.db.execute(sql.replace("%s", "?"), params)


class FakeRclone:
    """Dict-backed remote. Records calls; never touches a real remote."""

    def __init__(self):
        self.remote, self.calls, self.corrupt, self.fail_copy = {}, [], False, False

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "copyto":
            if self.fail_copy:
                raise subprocess.CalledProcessError(1, "rclone")
            data = Path(args[1]).read_bytes()
            if self.corrupt:
                data = data[:-1] + b"X"
            self.remote[args[2]] = data
            return ""
        if args[0] == "lsjson":
            data = self.remote.get(args[-1])
            if data is None:
                return "[]"
            return json.dumps([{"Name": "x", "Size": len(data), "IsDir": False,
                                "Hashes": {"md5": hashlib.md5(data).hexdigest()}}])
        raise AssertionError(f"unexpected rclone call {args}")


@pytest.fixture
def staging(tmp_path, monkeypatch):
    s = tmp_path / "staging"
    s.mkdir()
    monkeypatch.setattr(ing, "STAGING", s)
    monkeypatch.setattr(arc, "STAGING", s)
    return s


def make_video(path, seconds=1, freq=440):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=d={seconds}:s=160x90:r=10",
                    "-f", "lavfi", "-i", f"sine=f={freq}:d={seconds}", "-shortest", "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    return path


def ingest(con, path, **kw):
    return ing.ingest_file(con, path, settle=0.2, timeout=30, **kw)


# ---------------------------------------------------------------- ingest_file

def test_ingest_basic_idempotent_and_markers(staging):
    con = FakeCon()
    v = make_video(staging / "alian_myr5_ep1.mp4")
    (staging / "alian_myr5_ep1.marker.json").write_text(json.dumps({"markers": [{"t_ms": 1234, "tag": "clip_now"}]}))
    a = ingest(con, v)
    assert a["channel"] == "alian_myr5" and 900 < a["duration_ms"] < 1200
    assert a["asset_id"] == a["sha256"][:16] and json.loads(a["markers"]) == [{"t_ms": 1234, "tag": "clip_now"}]
    assert ingest(con, v)["asset_id"] == a["asset_id"]
    assert con.execute("select count(*) n from media_assets").fetchone()["n"] == 1


def test_ingest_refreshes_gone_path(staging):
    con = FakeCon()
    v = make_video(staging / "a.mp4")
    a = ingest(con, v)
    moved = staging / "sub" / "a_copy.mp4"
    moved.parent.mkdir()
    v.rename(moved)
    b = ingest(con, moved)
    assert b["asset_id"] == a["asset_id"] and b["local_path"] == str(moved.resolve())


def test_channel_resolution(staging):
    assert ing.resolve_channel(staging / "x.mp4", "pantheon") == "pantheon"
    with pytest.raises(ValueError):
        ing.resolve_channel(staging / "x.mp4", "forced")
    assert ing.resolve_channel(staging / "hexgenie_dev_a.mp4") == "hexgenie_dev"
    assert ing.resolve_channel(staging / "haunt_ar" / "clip.mp4") == "haunt_ar"       # name prefix beats folder too
    assert ing.resolve_channel(staging / "Some Show" / "clip.mp4") == "alian_myr5"     # unknown folder
    assert ing.resolve_channel(staging / "clip.mp4") == "alian_myr5"                   # default
    assert ing.resolve_channel(staging / "pantheon_x.mp4") == "pantheon"


def test_wait_for_stable_growing_file(staging):
    con = FakeCon()
    src = make_video(staging.parent / "src.mp4", seconds=2)
    dst = staging / "grow.mp4"
    data = src.read_bytes()
    dst.write_bytes(data[:100])

    def grow():
        for i in range(100, len(data), 20000):
            time.sleep(0.1)
            with open(dst, "ab") as f:
                f.write(data[i:i + 20000])
    t = threading.Thread(target=grow)
    t.start()
    a = ingest(con, dst)
    t.join()
    assert a["sha256"] == hashlib.sha256(data).hexdigest()     # hashed the complete file


def test_unreadable_file_times_out(staging):
    (staging / "bad.mp4").write_bytes(b"not a video")
    with pytest.raises(TimeoutError):
        ing.ingest_file(FakeCon(), staging / "bad.mp4", settle=0.1, timeout=1)


def test_watch_processes_existing_new_and_survives_failure(staging):
    con = FakeCon()
    make_video(staging / "old.mp4", freq=300)
    (staging / "broken.mp4").write_bytes(b"junk")
    got, stop = [], threading.Event()
    t = threading.Thread(target=ing.watch, args=(con, got.append, stop), kwargs=dict(settle=0.2, timeout=2))
    t.start()
    try:
        time.sleep(1)
        make_video(staging / "new.mp4", freq=500)
        deadline = time.time() + 20
        while len(got) < 2 and time.time() < deadline:
            time.sleep(0.2)
    finally:
        stop.set()
        t.join(10)
    assert sorted(a["source_name"] for a in got) == ["new.mp4", "old.mp4"]


# ---------------------------------------------------------------- OBS markers

def obs_fake(duration=5000, fail=False):
    o = ing.ObsMarkers(on_recording=lambda p: o.done.append(p))
    o.done = []

    def status():
        if fail:
            raise OSError("down")
        return SimpleNamespace(output_duration=duration)
    o._req = SimpleNamespace(get_record_status=status)
    return o


def ev(state, path=None):
    return SimpleNamespace(output_state=state, output_path=path)


STARTED, STOPPED = "OBS_WEBSOCKET_OUTPUT_STARTED", "OBS_WEBSOCKET_OUTPUT_STOPPED"


def test_obs_markers_sidecar_and_callback(tmp_path):
    o = obs_fake()
    with pytest.raises(ing.NotRecording):
        o.marker("clip_now")
    o.on_record_state_changed(ev(STARTED))
    o.on_stream_state_changed(ev(STARTED))
    assert o.marker("clip_now") == {"t_ms": 5000, "tag": "clip_now"}
    o.on_stream_state_changed(ev(STOPPED))
    rec = tmp_path / "rec.mkv"
    rec.write_bytes(b"x")
    o.on_record_state_changed(ev(STOPPED, str(rec)))
    side = json.loads((tmp_path / "rec.marker.json").read_text())
    assert [m["tag"] for m in side["markers"]] == ["stream:start", "clip_now", "stream:stop"]
    assert o.done == [str(rec)] and not o.recording
    o.on_record_state_changed(ev(STARTED))                      # clock reset
    assert o.markers == []


def test_obs_clock_fallback_monotonic():
    o = obs_fake(fail=True)
    o.on_record_state_changed(ev(STARTED))
    time.sleep(0.05)
    assert 40 <= o.marker("x")["t_ms"] < 2000


def test_sidecar_feeds_ingest(staging):
    v = make_video(staging / "rec.mp4")
    o = obs_fake()
    o.on_record_state_changed(ev(STARTED))
    o.marker("clip_now")
    o.on_record_state_changed(ev(STOPPED, str(v)))
    assert json.loads(ingest(FakeCon(), v)["markers"]) == [{"t_ms": 5000, "tag": "clip_now"}]


# ---------------------------------------------------------------- marker_app

@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    o = obs_fake()
    return TestClient(ing.marker_app(o), base_url="http://127.0.0.1:8797"), o


def test_marker_endpoint(client):
    c, o = client
    assert c.get("/marker/clip_now").status_code == 409
    o.on_record_state_changed(ev(STARTED))
    assert c.get("/marker/clip_now").json() == {"t_ms": 5000, "tag": "clip_now"}
    assert c.post("/marker/stream:start").status_code == 200
    assert c.get("/marker/with%20space-1").status_code == 200
    assert c.get("/marker/bad;tag").status_code == 400
    assert c.get("/marker/" + "a" * 65).status_code == 400
    assert [m["tag"] for m in o.markers] == ["clip_now", "stream:start", "with space-1"]


def test_marker_endpoint_refuses_foreign_host_and_origin(client):
    c, o = client
    o.on_record_state_changed(ev(STARTED))
    assert c.get("/marker/a", headers={"host": "evil.example"}).status_code == 403
    assert c.get("/marker/a", headers={"host": "127.0.0.1.evil.example"}).status_code == 403
    assert c.get("/marker/a", headers={"origin": "http://evil.example"}).status_code == 403
    assert c.get("/marker/a", headers={"host": "localhost:8797"}).status_code == 200
    assert c.get("/marker/a", headers={"host": "[::1]:8797"}).status_code == 200
    assert len(o.markers) == 2


# ---------------------------------------------------------------- archive / evict

@pytest.fixture
def asset(staging):
    con, rc = FakeCon(), FakeRclone()
    a = ingest(con, make_video(staging / "alian_myr5_v.mp4"))
    return con, rc, a


def test_archive_then_evict_happy_path(asset):
    con, rc, a = asset
    row = arc.archive(con, a["asset_id"], rc)
    assert row["status"] == "archived"
    assert row["cloud_uri"] == f"gdrive-archive:hive-social/raw/alian_myr5/{a['asset_id']}_alian_myr5_v.mp4"
    assert all(c[0] in ("copyto", "lsjson") for c in rc.calls)
    row = arc.evict(con, a["asset_id"], rc)
    assert row["status"] == "evicted" and row["local_path"] is None and not os.path.exists(a["local_path"])


def test_archive_remote_mismatch_not_recorded(asset):
    con, rc, a = asset
    rc.corrupt = True
    with pytest.raises(arc.ArchiveError):
        arc.archive(con, a["asset_id"], rc)
    row = con.execute("select * from media_assets").fetchone()
    assert row["cloud_uri"] is None and row["status"] == "new"
    rc.corrupt, rc.fail_copy = False, True
    with pytest.raises(subprocess.CalledProcessError):
        arc.archive(con, a["asset_id"], rc)
    assert con.execute("select cloud_uri from media_assets").fetchone()["cloud_uri"] is None


def test_evict_refuses_no_cloud_uri(asset):
    con, rc, a = asset
    with pytest.raises(arc.ArchiveError, match="cloud_uri"):
        arc.evict(con, a["asset_id"], rc)
    assert os.path.exists(a["local_path"]) and rc.calls == []


def test_evict_refuses_foreign_cloud_uri(asset):
    con, rc, a = asset
    con.execute("update media_assets set cloud_uri=%s", ("gdrive-archive:other/x.mp4",))
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, a["asset_id"], rc)
    assert os.path.exists(a["local_path"])


def test_evict_refuses_remote_mismatch_or_missing(asset):
    con, rc, a = asset
    arc.archive(con, a["asset_id"], rc)
    uri = con.execute("select cloud_uri from media_assets").fetchone()["cloud_uri"]
    rc.remote[uri] = b"different bytes"
    with pytest.raises(arc.ArchiveError, match="re-verification"):
        arc.evict(con, a["asset_id"], rc)
    del rc.remote[uri]
    with pytest.raises(arc.ArchiveError, match="re-verification"):
        arc.evict(con, a["asset_id"], rc)
    assert os.path.exists(a["local_path"])


@pytest.mark.parametrize("status", ["candidate", "rendered", "pending", "approved"])
def test_evict_refuses_live_clips(asset, status):
    con, rc, a = asset
    arc.archive(con, a["asset_id"], rc)
    con.execute("insert into clips (clip_id, asset_id, status) values (%s,%s,%s)", ("c1", a["asset_id"], status))
    with pytest.raises(arc.ArchiveError, match="in flight"):
        arc.evict(con, a["asset_id"], rc)
    assert os.path.exists(a["local_path"])


@pytest.mark.parametrize("status", ["scheduled", "rejected", "failed"])
def test_evict_allows_finished_clips(asset, status):
    con, rc, a = asset
    arc.archive(con, a["asset_id"], rc)
    con.execute("insert into clips (clip_id, asset_id, status) values (%s,%s,%s)", ("c1", a["asset_id"], status))
    assert arc.evict(con, a["asset_id"], rc)["status"] == "evicted"


def archived_at(con, rc, path):
    """Register `path` as an archived asset whose remote copy verifies perfectly (worst case for eviction guards)."""
    data = Path(path).read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    uri = f"gdrive-archive:hive-social/raw/c/{sha[:16]}_v.mp4"
    rc.remote[uri] = data
    con.execute("insert into media_assets (asset_id, sha256, channel, source_name, duration_ms, local_path, cloud_uri, "
                "status) values (%s,%s,'c','v.mp4',1000,%s,%s,'archived')", (sha[:16], sha, str(path), uri))
    return sha[:16]


def test_evict_refuses_outside_staging(staging, tmp_path):
    con, rc = FakeCon(), FakeRclone()
    outside = make_video(tmp_path / "elsewhere" / "v.mp4")
    aid = archived_at(con, rc, outside)
    with pytest.raises(arc.ArchiveError, match="outside staging"):
        arc.evict(con, aid, rc)
    assert outside.exists()


def test_evict_refuses_sibling_prefix_dir(staging, tmp_path):
    con, rc = FakeCon(), FakeRclone()
    sib = make_video(tmp_path / "staging_evil" / "v.mp4")          # string-prefix trap
    aid = archived_at(con, rc, sib)
    with pytest.raises(arc.ArchiveError, match="outside staging"):
        arc.evict(con, aid, rc)
    assert sib.exists()


def test_evict_refuses_dotdot_escape(staging, tmp_path):
    con, rc = FakeCon(), FakeRclone()
    outside = make_video(tmp_path / "outside" / "v.mp4")
    aid = archived_at(con, rc, f"{staging}/../outside/v.mp4")
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, aid, rc)
    assert outside.exists()


def test_evict_refuses_staging_dir_itself(staging):
    con, rc = FakeCon(), FakeRclone()
    f = make_video(staging / "v.mp4")
    aid = archived_at(con, rc, f)
    con.execute("update media_assets set local_path=%s", (str(staging),))
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, aid, rc)
    assert f.exists()


def test_evict_refuses_junction_out_of_staging(staging, tmp_path):
    con, rc = FakeCon(), FakeRclone()
    outside = make_video(tmp_path / "outside" / "v.mp4")
    link = staging / "jct"
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside.parent)], capture_output=True)
    if r.returncode:
        pytest.skip("cannot create junction")
    aid = archived_at(con, rc, link / "v.mp4")
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, aid, rc)
    assert outside.exists()
    os.rmdir(link)                                                    # removes the junction only


def test_evict_refuses_symlink_out_of_staging(staging, tmp_path):
    con, rc = FakeCon(), FakeRclone()
    outside = make_video(tmp_path / "outside" / "v.mp4")
    link = staging / "v.mp4"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("cannot create symlink without privilege")
    aid = archived_at(con, rc, link)
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, aid, rc)
    assert outside.exists()
    # dir symlink too
    dlink = staging / "dl"
    os.symlink(outside.parent, dlink, target_is_directory=True)
    con.execute("update media_assets set local_path=%s", (str(dlink / "v.mp4"),))
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, aid, rc)
    assert outside.exists()


def test_evict_refuses_missing_local(asset):
    con, rc, a = asset
    arc.archive(con, a["asset_id"], rc)
    os.remove(a["local_path"])
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, a["asset_id"], rc)
    con.execute("update media_assets set local_path=NULL")
    with pytest.raises(arc.ArchiveError):
        arc.evict(con, a["asset_id"], rc)


def test_unknown_asset():
    with pytest.raises(arc.ArchiveError):
        arc.evict(FakeCon(), "nope", FakeRclone())


# ---------------------------------------------------------------- live (read-only OBS)

@pytest.mark.live
def test_live_obs_connects_read_only():
    o = ing.ObsMarkers().start()
    try:
        assert o._req.get_version().obs_version
        o._req.get_record_status()
    finally:
        o.stop()
