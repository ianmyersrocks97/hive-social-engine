"""Gate 3: synthetic metrics -> new scoring_weights.yaml -> different ranking of a real, already cut VOD.
Runs in its own database and config folder, so invented numbers never reach the real weights."""
import json
import os
import random
import shutil
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.live


def test_loop_shifts_ranking(tmp_path, monkeypatch):
    import psycopg

    import hive_core
    import hive_cut
    from hive_pulse import collect, embed_clip, tune
    real = os.environ["HIVE_DB_URL"]
    with hive_core.connect() as con:
        vod = con.execute("select * from media_assets where status in ('cut','archived') order by duration_ms desc limit 1").fetchone()
    if not vod:
        pytest.skip("cut a VOD first")
    with psycopg.connect(real, autocommit=True) as c:
        c.execute("drop database if exists hive_social_test with (force)")
        c.execute("create database hive_social_test")
    monkeypatch.setenv("HIVE_DB_URL", real.rsplit("/", 1)[0] + "/hive_social_test")
    shutil.copytree(hive_core.CONFIG, tmp_path / "config")
    monkeypatch.setattr(hive_core, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(hive_core, "VAULT_QUEUE", tmp_path / "queue")
    hive_core.migrate()
    now, rnd = datetime.now(timezone.utc), random.Random(7)
    with hive_core.connect() as con:
        con.execute("insert into media_assets (asset_id, sha256, channel, source_name, duration_ms, local_path, markers, status) values (%s,%s,%s,%s,%s,%s,%s::jsonb,'cut')",
                    (vod["asset_id"], vod["sha256"], vod["channel"], vod["source_name"], vod["duration_ms"], vod["local_path"], json.dumps(vod["markers"])))
        for i in range(40):       # audiences in this made-up world like fast talking and dislike loud, cutty clips
            f = {k: round(rnd.random(), 3) for k in ("hook", "pacing", "energy", "marker", "motion")}
            con.execute("""insert into clips (clip_id, asset_id, start_ms, end_ms, hook_score, pacing_score, final_score, features, tags, title, hook_text)
                           values (%s,%s,%s,%s,.5,.5,.5,%s::jsonb,%s::jsonb,%s,%s)""",
                        (f"t{i}", vod["asset_id"], i * 1000, i * 1000 + 20000, json.dumps(f), json.dumps([f"scene:{'cutty' if f['motion'] > .5 else 'static'}"]),
                         f"clip {i}", f"hook line number {i}"))
            con.execute("""insert into published_posts (clip_id, platform, postiz_post_id, caption, status, published_at) values (%s,'youtube',%s,'c','published',%s)""",
                        (f"t{i}", f"p{i}", now - timedelta(hours=26)))
        def fake_youtube(post):
            f = con.execute("select features from clips where clip_id = %s", (post["clip_id"],)).fetchone()["features"]
            return {"views": int(10 ** (2 + 2 * f["pacing"] - 1.5 * f["motion"] - f["energy"]))}
        assert collect.collect(con, now, {"youtube": fake_youtube, "default": None}, reconcile_first=False)["stored"] == 40
        embed_clip(con, "t0"), embed_clip(con, "t1")
        before = [r["start_ms"] for r in hive_cut.rescore(con, vod["asset_id"], hive_core.config("scoring_weights"))]
        res = tune.weekly(con, now + timedelta(minutes=1))
        cfg = hive_core.config("scoring_weights")
        after = [r["start_ms"] for r in hive_cut.rescore(con, vod["asset_id"], cfg)]
        moved = sum(a != b for a, b in zip(before, after))
        print(f"\nweights {res['weights']}\ntag_bias {cfg['tag_bias']}\n{moved} of {len(before)} candidates changed rank; top 5 {before[:5]} -> {after[:5]}")
        assert res["changed"] and cfg["version"] == 2 and moved >= 2 and sorted(before) == sorted(after)
        assert cfg["weights"]["pacing"] > .2 and cfg["weights"]["motion"] < .1
        again = tune.weekly(con, now + timedelta(minutes=2))      # same evidence must not count twice
        assert not again["changed"] and hive_core.config("scoring_weights") == cfg
    with psycopg.connect(real, autocommit=True) as c:
        c.execute("drop database hive_social_test with (force)")
