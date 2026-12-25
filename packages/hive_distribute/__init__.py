"""Distribute lane: approved review notes -> Postiz drafts/schedules, with a DB row written before every submit."""
from __future__ import annotations

import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import hive_core
from . import postiz, review

YT_VISIBILITY = os.environ.get("HIVE_YT_VISIBILITY", "public")   # public|unlisted|private
DONE = ("draft", "scheduled", "published")


def _problems(path: Path, lines: list[str]) -> None:
    text = re.sub(r"\n## Problems\n.*\Z", "", path.read_text("utf-8"), flags=re.S).rstrip("\n")
    path.write_text(text + "\n\n## Problems\n" + "\n".join(f"- {x}" for x in lines) + "\n", "utf-8", newline="\n")


def _mark_scheduled(path: Path) -> None:
    text = path.read_text("utf-8")
    m = re.match(r"\A---\r?\n.*?\r?\n---\r?\n", text, re.S)
    if m:
        head = re.sub(r"(?m)^status:.*$", "status: scheduled", m.group(0), count=1)
        path.write_text(head + text[m.end():], "utf-8", newline="")


def _settings(platform: str, title: str | None) -> dict:
    return {"title": title, "type": YT_VISIBILITY, "selfDeclaredMadeForKids": "no"} if platform == "youtube" else {}


def distribute(con, note_path, kind: str = "schedule") -> dict:
    """Submit every ticked item of an approved note. Returns {scheduled, skipped, failed, uncertain, errors}."""
    if kind not in ("draft", "schedule"):
        raise ValueError("kind must be 'draft' or 'schedule'")
    path = Path(note_path)
    out = {"scheduled": [], "skipped": [], "failed": [], "uncertain": [], "errors": []}
    try:
        items = review.approved(path)
    except review.ReviewError as ex:
        out["errors"] = ex.errors
        _problems(path, ex.errors)
        return out
    if not items:
        return out
    try:
        ints = [i for i in postiz.integrations() if not i["disabled"]]
    except postiz.PostizError as ex:
        out["errors"] = [f"Postiz unavailable: {ex}"]
        _problems(path, out["errors"])
        return out
    sched = hive_core.config("channels")["schedule"]
    uploads: dict[str, str] = {}
    for it in items:
        label, platform = f"{it['clip_id']}:{it['platform']}", it["platform"]
        clip = con.execute("select render_path, render_lane from clips where clip_id=%s", (it["clip_id"],)).fetchone()
        if not clip or not clip["render_path"] or not Path(clip["render_path"]).exists():
            out["failed"].append(label)
            out["errors"].append(f"{label}: clip has no rendered file")
            continue
        if why := review.stale(it, clip["render_path"]):
            out["failed"].append(label)
            out["errors"].append(f"{label}: {why}")
            continue
        title, body = review.split_copy(platform, it["copy"])
        row = con.execute(
            "insert into published_posts(clip_id, platform, caption, render_lane, status) values (%s,%s,%s,%s,'submitting') "
            "on conflict (clip_id, platform) do update set caption=excluded.caption, status='submitting' "
            "where published_posts.status='failed' and published_posts.postiz_post_id is null returning post_id", (it["clip_id"], platform, it["copy"], clip["render_lane"])).fetchone()
        if not row:
            st = con.execute("select status from published_posts where clip_id=%s and platform=%s", (it["clip_id"], platform)).fetchone()["status"]
            out["skipped"].append(f"{label} ({st})")
            if st not in DONE:
                out["errors"].append(f"{label}: already {st}, not retried automatically")
            continue
        pid, integ, when = row["post_id"], None, it["when"]
        try:
            mine = [i for i in ints if i["identifier"] == platform]
            if len(mine) != 1:
                raise postiz.PostizError(f"{len(mine)} Postiz channels for {platform}; need exactly 1")
            integ = mine[0]["id"]
            now = datetime.now(timezone.utc)
            if when <= now + review.MIN_LEAD:
                when = review.next_slot(platform, review._taken(con, platform), now, sched)
            if it["clip_id"] not in uploads:
                uploads[it["clip_id"]] = postiz.upload(clip["render_path"])["path"]
                if why := review.stale(it, clip["render_path"]):      # it changed while it was being uploaded
                    del uploads[it["clip_id"]]
                    raise postiz.PostizError(why)
            res = postiz.schedule(integ, when, body, uploads[it["clip_id"]], _settings(platform, title), kind)
        except postiz.Uncertain as ex:
            con.execute("update published_posts set status='uncertain', integration_id=%s, scheduled_at=%s where post_id=%s", (integ, when, pid))
            out["uncertain"].append(label)
            out["errors"].append(f"{label}: UNCERTAIN, check Postiz before retrying: {ex}")
        except (postiz.PostizError, OSError, ValueError, RuntimeError) as ex:
            con.execute("update published_posts set status='failed' where post_id=%s", (pid,))
            out["failed"].append(label)
            out["errors"].append(f"{label}: {ex}")
        else:
            con.execute("update published_posts set status=%s, integration_id=%s, postiz_post_id=%s, scheduled_at=%s where post_id=%s",
                        ("draft" if kind == "draft" else "scheduled", integ, res["postId"], when, pid))
            con.execute("update clips set status='scheduled' where clip_id=%s", (it["clip_id"],))
            out["scheduled"].append(label)
            try:
                from hive_pulse import embed_clip
                embed_clip(con, it["clip_id"])
            except Exception:   # embeddings must never undo a scheduled post
                pass
    if out["errors"]:
        _problems(path, out["errors"])
    else:
        _mark_scheduled(path)
    return out


def watch(con, poll: float = 5.0, max_polls: int | None = None, kind: str = "schedule") -> None:
    """Poll VAULT_QUEUE for approved notes whose mtime has been stable for one poll, and distribute them."""
    last: dict[Path, float] = {}
    done: dict[Path, float] = {}
    n = 0
    while max_polls is None or n < max_polls:
        n += 1
        for p in hive_core.VAULT_QUEUE.glob("*.md"):
            try:
                m = p.stat().st_mtime
                if m == done.get(p) or last.get(p) != m:
                    last[p] = m
                    continue
                if review.frontmatter(p.read_text("utf-8")).get("status") != "approved":
                    continue
                print(f"distributing {p.name}", file=sys.stderr)
                distribute(con, p, kind)
                done[p] = last[p] = p.stat().st_mtime
            except Exception as ex:   # one bad note must not stop the loop
                print(f"{p.name}: {type(ex).__name__}: {ex}", file=sys.stderr)
                done[p] = last[p] = p.stat().st_mtime if p.exists() else 0
        if max_polls is None or n < max_polls:
            time.sleep(poll)
