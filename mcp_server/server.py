"""HIVE-Social over MCP, plus the same pipeline as a command line.

MCP (stdio):  python mcp_server/server.py
Daemon:       python mcp_server/server.py daemon     (staging watcher, OBS markers, approvals, metrics)
One VOD:      python mcp_server/server.py run <video> [channel]
B-roll pool:  python mcp_server/server.py broll <channel>   (local LTX, needs about 40 GB of free memory)
"""
from __future__ import annotations

import functools
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP

from hive_core import STAGING, VAULT_QUEUE, config, connect, migrate

mcp = FastMCP("hive-social")
LOOSE = "exists (select 1 from clips c where c.asset_id = a.asset_id and c.status in ('candidate','rendered'))"


def tool(fn):
    """Tools are blocking and slow: run them on a worker thread, off the MCP event loop."""
    @functools.wraps(fn)
    async def run(**kw):
        return await anyio.to_thread.run_sync(functools.partial(fn, **kw))
    mcp.add_tool(run)
    return fn


def _plain(x):
    return json.loads(json.dumps(x, default=str))


@tool
def ingest_vod(path: str, channel: str = "") -> dict:
    """Register a finished recording. channel: a key from channels.yaml, or empty to auto-detect."""
    import hive_ingest
    with connect() as con:
        return _plain(hive_ingest.ingest_file(con, path, channel or None))


@tool
def generate_cuts(asset_id: str, count: int = 5) -> list[dict]:
    """Transcribe, find scenes, score hooks and write .otio cut lists. Slow: minutes for a long VOD."""
    import hive_cut
    with connect() as con, gpu(con):
        return _plain(hive_cut.cut(con, asset_id, max(1, min(count, 10))))


@tool
def render_clip(clip_id: str, lane: str = "fast", style: str = "") -> dict:
    """Render one clip to a captioned 9:16 MP4. style: retro_broadcast, devlog_motion, horror_teaser, explainer_diag, fast (plain FFmpeg)
    or studio (DaVinci Resolve); empty = the clip's `style:` marker, then its channel's default. lane=studio is the same as style=studio."""
    import hive_render
    if lane not in ("fast", "studio"):
        raise ValueError("lane must be fast or studio")
    with connect() as con, gpu(con):
        return _plain(hive_render.render(con, clip_id, lane, style))


@tool
def queue_review(clip_ids: list[str]) -> str:
    """Write rendered clips with platform copy to today's Obsidian review note. Returns the note path."""
    with connect() as con:
        return _review(con, clip_ids)


@tool
def schedule_post(note_path: str) -> dict:
    """Schedule a review note in Postiz. Refuses unless a person set `status: approved` in the note."""
    from hive_distribute import distribute
    note = Path(note_path).resolve()
    if note.parent != VAULT_QUEUE.resolve() or note.suffix != ".md":
        raise ValueError(f"only review notes in {VAULT_QUEUE} can be scheduled")
    if review_status(note) != "approved":
        raise ValueError("a person has not set `status: approved` in this note yet")
    with connect() as con:
        return _plain(distribute(con, note))


def review_status(note) -> str | None:
    from hive_distribute import review
    return review.frontmatter(note.read_text("utf-8")).get("status")


@tool
def query_analytics(channel: str = "", limit: int = 50) -> list[dict]:
    """Published clips with their latest metrics. A null metric means the platform does not report it."""
    with connect() as con:
        return _plain(con.execute(
            """select a.channel, c.clip_id, c.title, c.final_score, c.render_style, p.platform, p.status, p.published_at,
                      s.horizon, s.views, s.avg_view_s, s.hold_3s_rate, s.likes, s.shares, s.comments, s.link_clicks
               from published_posts p join clips c using (clip_id) join media_assets a using (asset_id)
               left join lateral (select * from engagement_snapshots e where e.post_id = p.post_id
                                  order by captured_at desc limit 1) s on true
               where %s = '' or a.channel = %s order by p.created_at desc limit %s""",
            (channel, channel, max(1, min(limit, 500)))).fetchall())


@tool
def pipeline_status() -> dict:
    """Counts by state, and every failure with its reason."""
    with connect() as con:
        out = {t: {r["status"]: r["n"] for r in con.execute(f"select status, count(*) n from {t} group by 1")}
               for t in ("media_assets", "clips", "published_posts")}
        out["failures"] = con.execute(
            "select asset_id, source_name, error from media_assets where status = 'failed'").fetchall()
        return _plain(out)


def _review(con, clip_ids: list[str]) -> str:
    from hive_distribute import copywriter, postiz, review
    channels, clips = config("channels")["channels"], []
    for cid in clip_ids:
        row = con.execute("""select c.*, a.channel from clips c join media_assets a using (asset_id)
                             where clip_id = %s and c.status in ('rendered','pending')""", (cid,)).fetchone()
        if not row:
            raise ValueError(f"{cid} is not a rendered clip waiting for review")
        row["copy"] = copywriter.adapt(row, channels[row["channel"]])
        con.execute("update clips set copy = %s::jsonb where clip_id = %s", (json.dumps(row["copy"]), cid))
        clips.append(row)
    try:
        accounts = {i["identifier"]: f"{i['name']} (@{i['profile']})" for i in postiz.integrations() if not i["disabled"]}
    except postiz.PostizError:
        accounts = {}
    path = review.write_note(con, clips, date.today(), accounts)
    con.execute("update clips set status = 'pending' where clip_id = any(%s)", (clip_ids,))
    return str(path)


@contextmanager
def gpu(con):
    """One heavy job at a time across the daemon, the CLI and every MCP client. Postgres frees it if the holder dies."""
    con.execute("select pg_advisory_lock(7301)")
    try:
        yield
    finally:
        con.execute("select pg_advisory_unlock(7301)")


def process(con, asset: dict, count: int = 5, lane: str = "fast", retry: bool = False) -> dict:
    """VOD to rendered clips to review note, no human in between. Stops before anything public.
    'cutting', or 'cut' with clips nobody rendered or queued, while we hold the lock = an earlier run died: carry on."""
    import hive_cut
    import hive_render
    aid = asset["asset_id"]
    with gpu(con):
        now = con.execute(f"select status, {LOOSE} loose from media_assets a where asset_id = %s", (aid,)).fetchone()
        if not (now["status"] in ("new", "cutting") or (retry and (now["status"] == "failed" or now["loose"]))):
            return {"asset_id": aid, "skipped": now["status"]}
        done, failed = [], {}
        for c in hive_cut.cut(con, aid, count):
            if c["status"] not in ("candidate", "rendered", "failed"):
                continue          # already with a person or scheduled
            try:
                try:
                    hive_render.render(con, c["clip_id"], lane, "")
                except Exception as ex:   # a broken look must not cost the clip: render it plain and say why
                    failed[c["clip_id"]] = f"rendered plain, style failed: {ex}"[:500]
                    hive_render.render(con, c["clip_id"], lane, "fast")
                done.append(c["clip_id"])
            except Exception as ex:   # one bad clip must not lose the others
                failed[c["clip_id"]] = str(ex)[:500]
                con.execute("update clips set status = 'failed' where clip_id = %s", (c["clip_id"],))
        if failed:
            con.execute("update media_assets set error = %s where asset_id = %s", (json.dumps(failed)[:2000], aid))
        return {"asset_id": aid, "rendered": done, "failed": failed, "note": _review(con, done) if done else None}


def daemon() -> None:
    import logging

    import uvicorn

    import hive_distribute
    import hive_ingest
    from hive_pulse import collect, tune

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("obsws_python").setLevel(logging.CRITICAL)   # one line from hive_ingest is enough
    say = lambda x: print(json.dumps(_plain(x)), flush=True)

    def backlog():
        """Once at start: finish what a crash or reboot interrupted."""
        with connect() as con:
            for a in con.execute(f"select * from media_assets a where status in ('new','cutting') or (status = 'cut' and {LOOSE})").fetchall():
                try:
                    say(process(con, a, retry=True))
                except Exception as ex:
                    print(f"[backlog] {a['asset_id']}: {ex}", flush=True)

    def loop(name, fn):
        def run():
            while True:
                try:
                    with connect() as con:
                        fn(con)
                except Exception as ex:
                    print(f"[{name}] {type(ex).__name__}: {ex}", flush=True)
                time.sleep(30)
        threading.Thread(target=run, name=name, daemon=True).start()

    def metrics(con):
        while True:
            now = datetime.now(timezone.utc)
            collect.collect(con, now)
            if tune.due(now):
                tune.weekly(con)
            time.sleep(900)

    def archive(con):
        """Processed raw VODs go to Drive; the staging copy goes 3 days later if nothing still needs it."""
        from hive_ingest import archive as a
        while True:
            for r in con.execute(f"select asset_id from media_assets a where status = 'cut' and not {LOOSE}").fetchall():
                try:
                    a.archive(con, r["asset_id"])
                except Exception as ex:   # one missing file or slow upload must not block the rest
                    print(f"[archive] {r['asset_id']}: {ex}"[:400], flush=True)
            old = datetime.now(timezone.utc) - timedelta(days=3)
            for r in con.execute("select asset_id, local_path from media_assets where status = 'archived' and created_at < %s", (old,)).fetchall():
                try:
                    a.evict(con, r["asset_id"])
                except a.ArchiveError:
                    pass   # clips still in review, or the file is an OBS original outside staging: keep it
            time.sleep(1800)

    # OBS calls back on its event thread, so the long work runs on its own thread
    obs = hive_ingest.ObsMarkers(on_recording=lambda p: threading.Thread(target=_obs_done, args=(p,)).start())

    def _obs_done(path):
        with connect() as con:   # recordings stay where OBS put them; only STAGING files can ever be evicted
            say(process(con, hive_ingest.ingest_file(con, path)))

    loop("staging", lambda con: hive_ingest.watch(con, lambda a: say(process(con, a))))
    loop("approvals", hive_distribute.watch)
    loop("metrics", metrics)
    loop("archive", archive)
    threading.Thread(target=obs.run, name="obs", daemon=True).start()
    threading.Thread(target=backlog, name="backlog", daemon=True).start()
    uvicorn.run(hive_ingest.marker_app(obs), host="127.0.0.1", port=8797, log_level="warning")


def _private_stdio() -> None:
    """Windows: DLL loads and child processes hang on fd 0 while MCP is blocked reading it, and any stray native
    print on fd 1 corrupts the protocol. MCP keeps private copies; everything else sees NUL and stderr."""
    rin, rout = os.dup(0), os.dup(1)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)
    sys.stdin, sys.stdout = open(rin, encoding="utf-8"), open(rout, "w", encoding="utf-8")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "mcp"
    if cmd == "mcp":
        _private_stdio()
        mcp.run()
    elif cmd == "migrate":
        print(migrate())
    elif cmd == "daemon":
        STAGING.mkdir(parents=True, exist_ok=True)
        daemon()
    elif cmd == "broll" and len(sys.argv) > 2:
        from hive_render import broll
        with connect() as c, gpu(c):
            print(json.dumps(broll.make(sys.argv[2]), indent=2))
    elif cmd == "run" and len(sys.argv) > 2:
        import hive_ingest
        with connect() as c:
            print(json.dumps(_plain(process(c, hive_ingest.ingest_file(c, sys.argv[2], *sys.argv[3:4]), retry=True)), indent=2))
    else:
        sys.exit(__doc__)
