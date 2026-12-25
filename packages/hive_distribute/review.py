"""Obsidian review queue: write a note per batch, parse it back strictly once the human sets status: approved.
The note names the exact file a person looked at (`Version:`); a clip that changed since then is never sent."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

import hive_core
from . import copywriter

TIME_FMT = "%Y-%m-%d %H:%M"
ITEM = re.compile(r"^- \[([ xX])\] ([A-Za-z0-9_-]+):([a-z0-9_]+)\s*$")
MIN_LEAD = timedelta(minutes=10)
VERSION = re.compile(r"^Version: ([0-9a-f]{12})\b")
CHANGED = re.compile(r"^Changed \d{4}-\d\d-\d\d \d\d:\d\d, after this note was written: ")
EDIT_URL = "http://127.0.0.1:8797/edit/"


class ReviewError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def version(path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:12]


def _version_line(clip_id: str, render) -> str:
    return f"Version: {version(render)} · [Trim this clip]({EDIT_URL}{clip_id})"


def locked(con, clip_id: str) -> str | None:
    """Why this clip may not change any more, or None."""
    row = con.execute("select c.status, (select max(p.platform) from published_posts p where p.clip_id = c.clip_id and p.status <> 'failed') posted from clips c where c.clip_id = %s",
                      (clip_id,)).fetchone()
    if row["status"] in ("approved", "scheduled"):
        return f"is already {row['status']}"
    if row.get("posted"):
        return f"was already sent to {row['posted']}"
    for p in hive_core.VAULT_QUEUE.glob("*.md"):
        text = p.read_text("utf-8")
        if frontmatter(text).get("status") == "approved" and any((m := ITEM.match(x)) and m.group(1) != " " and m.group(2) == clip_id for x in text.splitlines()):
            return f"is approved in the review note {p.name}"
    return None


def _restamp(p: Path, clip_id: str, now: str) -> bool:
    """Put the new version in one note. False = nothing to do, or the owner saved the note at this very moment (try again; if it never works
    the note keeps the old version, and distribute() refuses it)."""
    before = p.read_bytes()
    text = before.decode("utf-8")
    head = f"## {clip_id} "
    if head not in text or frontmatter(text).get("status") in ("approved", "scheduled") or now in text.splitlines():      # the last: same picture and sound as before
        return False
    lines, mine, fence, at = [], False, False, None
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        elif not fence:
            if line.startswith("## "):
                mine = line.startswith(head)
                at = len(lines) + 1 if mine else at
            if mine and (VERSION.match(line) or CHANGED.match(line)):
                continue
            if (m := ITEM.match(line)) and m.group(2) == clip_id:
                line = f"- [ ] {clip_id}:{m.group(3)}"
        lines.append(line)
        if mine and not fence and line.startswith("File: "):
            at = len(lines)
    if at is None:                                      # its heading is only quoted in somebody's text
        return False
    lines[at:at] = [now, f"Changed {datetime.now():{TIME_FMT}}, after this note was written: watch it again, then tick the platforms you want."]
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", "utf-8", newline="\n")
        if p.read_bytes() != before:
            return False
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def changed(clip_id: str, render) -> list[Path]:
    """The clip was rendered again: in every waiting note, name the new version and clear its ticks, so an old look cannot approve it."""
    out, now = [], _version_line(clip_id, render)
    for p in hive_core.VAULT_QUEUE.glob("*.md"):
        if not any(_restamp(p, clip_id, now) for _ in range(5)):
            continue
        thumb = Path(render).with_suffix(".jpg")
        if thumb.exists():
            (p.parent / "media").mkdir(exist_ok=True)
            shutil.copyfile(thumb, p.parent / "media" / f"{clip_id}.jpg")
        out.append(p)
    return out


def stale(item: dict, render) -> str | None:
    """Is this file the one the person saw when they ticked it? None = yes."""
    if item["version"]:
        same = item["version"] == version(render)
    else:                                               # a note from before versions existed: only a file from an earlier day is surely the one he saw
        same = str(datetime.fromtimestamp(os.path.getmtime(render)).date()) < item["day"]
    return None if same else "the clip was changed after this note was written; watch it again and queue it for review again"


def _dt(v):
    return datetime.fromisoformat(v) if isinstance(v, str) else v


def _taken(con, platform: str) -> list[datetime]:
    rows = con.execute("select scheduled_at from published_posts where platform=%s and scheduled_at is not null "
                       "and status in ('draft','scheduled','published','submitting','uncertain')", (platform,)).fetchall()
    return [_dt(r["scheduled_at"]).astimezone(timezone.utc) for r in rows if r["scheduled_at"]]


def next_slot(platform: str, taken: list[datetime], now: datetime, sched: dict) -> datetime:
    """First configured window (UTC) after now+10min that is >= min_gap_hours from every taken time."""
    tz, gap = ZoneInfo(sched["timezone"]), timedelta(hours=sched.get("min_gap_hours", 4))
    times = sched["windows"].get(platform, sched["windows"]["default"])
    start = now.astimezone(tz).date()
    for d in range(60):
        for hhmm in times:
            h, m = map(int, hhmm.split(":"))
            t = datetime.combine(start + timedelta(days=d), datetime.min.time(), tz).replace(hour=h, minute=m).astimezone(timezone.utc)
            if t > now + MIN_LEAD and all(abs(t - x) >= gap for x in taken):
                return t
    raise RuntimeError(f"no free slot for {platform} in 60 days")


def _local(t: datetime, sched: dict) -> str:
    return t.astimezone(ZoneInfo(sched["timezone"])).strftime(TIME_FMT)


def split_copy(platform: str, copy: str) -> tuple[str | None, str]:
    if platform in copywriter.HAS_TITLE:
        title, _, body = copy.strip().partition("\n")
        return title.strip(), body.strip()
    return None, copy.strip()


def _copy_text(platform: str, c: dict) -> str:
    body = copywriter.full_body(c)
    return f"{c.get('title') or ''}\n\n{body}" if platform in copywriter.HAS_TITLE else body


def _channel(con, clip: dict, chans: dict) -> tuple[str, dict]:
    row = con.execute("select channel from media_assets where asset_id=%s", (clip["asset_id"],)).fetchone()
    key = (row or {}).get("channel") or chans["default"]
    return key, chans["channels"].get(key) or chans["channels"][chans["default"]]


def write_note(con, clips: list[dict], day, accounts: dict[str, str] | None = None) -> Path:
    """Write VAULT_QUEUE/<day>.md (or -2, -3 ... if one exists: a human may have edited it). Marks clips pending."""
    import json
    chans = hive_core.config("channels")
    sched, postiz_ok = chans["schedule"], set(chans["postiz_platforms"])
    now = datetime.now(timezone.utc)
    q = hive_core.VAULT_QUEUE
    (q / "media").mkdir(parents=True, exist_ok=True)
    day = day if isinstance(day, str) else day.isoformat()
    path, n = q / f"{day}.md", 1
    while path.exists():
        n += 1
        path = q / f"{day}-{n}.md"
    reserved = _reserved(q, ZoneInfo(sched["timezone"]))
    taken: dict[str, list[datetime]] = {}
    body = []
    for clip in clips:
        _, ch = _channel(con, clip, chans)
        copy = clip.get("copy")
        copy = json.loads(copy) if isinstance(copy, str) else copy
        if not copy:
            copy = copywriter.adapt(clip, ch)
            con.execute("update clips set copy=%s where clip_id=%s", (json.dumps(copy), clip["clip_id"]))
        render = Path(clip["render_path"]) if clip.get("render_path") else None
        thumb = render.with_suffix(".jpg") if render else None
        if thumb and thumb.exists():
            shutil.copyfile(thumb, q / "media" / f"{clip['clip_id']}.jpg")
        body += [f"## {clip['clip_id']} — {clip.get('title') or ''}",
                 f"![[media/{clip['clip_id']}.jpg]]" if thumb and thumb.exists() else "(no thumbnail)",
                 f"File: [{render.name}]({render.as_uri()})" if render else "File: (not rendered)",
                 *([_version_line(clip["clip_id"], render)] if render and render.exists() else []),
                 f"Score: {float(clip.get('final_score') or 0):.2f} · Look: {clip.get('render_style') or 'fast'}"
                 + (" · has AI-generated b-roll: tick the platform's AI/altered-content box" if clip.get("render_style") == "horror_teaser" else ""), ""]
        for p in ch["platforms"]:
            if p not in copywriter.LIMITS:
                continue
            c = copy.get(p) or copywriter.fit(p, clip.get("title"), clip.get("title") or "", [])
            text = _copy_text(p, c).replace("```", "'''")
            if p in postiz_ok:
                if p not in taken:
                    taken[p] = _taken(con, p) + reserved.get(p, [])
                t = next_slot(p, taken[p], now, sched)
                taken[p].append(t)
                body += [f"- [x] {clip['clip_id']}:{p}", f"when: {_local(t, sched)}", "```text", text, "```", ""]
            else:
                body += [f"### Post by hand: {p}", "```text", text, "```", ""]
        con.execute("update clips set status='pending' where clip_id=%s and status in ('candidate','rendered')", (clip["clip_id"],))
    head = ["---", "status: pending", f"day: {day}", f"clips: [{', '.join(c['clip_id'] for c in clips)}]", "---",
            f"# Social queue {day}",
            f"Edit copy blocks freely. Untick a box to skip a platform. Times are {sched['timezone']} ({TIME_FMT}). "
            "Set `status: approved` above when done; the distributor takes it from there.", "",
            "Posts go out publicly on: " + (", ".join(f"{p} → **{n}**" for p, n in sorted((accounts or {}).items()) if p in postiz_ok)
                                            or "(Postiz was unreachable, check the accounts there)"), ""]
    path.write_text("\n".join(head + body), "utf-8", newline="\n")
    return path


def frontmatter(text: str) -> dict:
    """YAML, because Obsidian's Properties panel rewrites `clips: [a, b]` as a block list."""
    m = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    try:
        out = yaml.safe_load(m.group(1)) if m else {}
    except yaml.YAMLError:
        return {}
    return out if isinstance(out, dict) else {}


def _reserved(q: Path, tz) -> dict[str, list[datetime]]:
    """Times already promised in other notes that are still waiting."""
    out: dict[str, list[datetime]] = {}
    for p in q.glob("*.md"):
        text = p.read_text("utf-8")
        if frontmatter(text).get("status") not in ("pending", "approved"):
            continue
        platform = None
        for line in text.splitlines():
            if m := ITEM.match(line):
                platform = m.group(3) if m.group(1) != " " else None
            elif platform and line.startswith("when:"):
                try:
                    out.setdefault(platform, []).append(
                        datetime.strptime(line[5:].strip(), TIME_FMT).replace(tzinfo=tz).astimezone(timezone.utc))
                except ValueError:
                    pass
                platform = None
    return out


def approved(path) -> list[dict]:
    """-> [{clip_id, platform, copy, when(UTC datetime), version, day}] for ticked items. Raises ReviewError listing bad lines."""
    text = Path(path).read_text("utf-8")
    fm = frontmatter(text)
    if fm.get("status") != "approved":
        return []
    chans = hive_core.config("channels")
    tz, clips, ok = ZoneInfo(chans["schedule"]["timezone"]), set(map(str, fm["clips"] if isinstance(fm.get("clips"), list) else [fm.get("clips")])), set(chans["postiz_platforms"])
    items, errors, cur, fence, seen, section = [], [], None, None, {}, ""
    for no, line in enumerate(text.splitlines(), 1):
        if fence is not None:
            if line.strip() == "```":
                if cur:
                    cur["copy"] = "\n".join(fence).strip()
                cur, fence = None, None
            else:
                fence.append(line)
            continue
        if line.startswith("## "):
            section = line[3:].split(" ")[0]
        elif v := VERSION.match(line):
            seen[section] = v.group(1)
        m = ITEM.match(line)
        if m:
            cur = None
            clip_id, platform = m.group(2), m.group(3)
            if m.group(1) == " ":
                continue
            if clip_id not in clips or platform not in ok:
                errors.append(f"line {no}: unknown clip or platform: {line.strip()}")
                continue
            cur = {"clip_id": clip_id, "platform": platform, "copy": None, "when": None, "line": no}
            items.append(cur)
        elif cur and line.startswith("when:"):
            try:
                cur["when"] = datetime.strptime(line[5:].strip(), TIME_FMT).replace(tzinfo=tz).astimezone(timezone.utc)
            except ValueError:
                cur["when"] = False
                errors.append(f"line {no}: cannot parse time (want {TIME_FMT}): {line.strip()}")
        elif line.startswith("```"):
            fence = []
        elif line.startswith("#"):
            cur = None
    if fence is not None:
        errors.append("unterminated code fence")
    for it in items:
        if it["when"] is None:
            errors.append(f"line {it['line']}: no valid 'when:' line for {it['clip_id']}:{it['platform']}")
        if not it["copy"]:
            errors.append(f"line {it['line']}: empty copy for {it['clip_id']}:{it['platform']}")
        else:
            title, body = split_copy(it["platform"], it["copy"])
            why = copywriter.check(it["platform"], title, body)
            if why:
                errors.append(f"line {it['line']}: {it['clip_id']}:{it['platform']}: {why}")
    if errors:
        raise ReviewError(errors)
    return [{**{k: it[k] for k in ("clip_id", "platform", "copy", "when")}, "version": seen.get(it["clip_id"]), "day": str(fm.get("day") or "")} for it in items]
