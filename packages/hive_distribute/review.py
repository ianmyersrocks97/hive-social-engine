"""Obsidian review queue: write a note per batch, parse it back strictly once the human sets status: approved."""
from __future__ import annotations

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


class ReviewError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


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
    """-> [{clip_id, platform, copy, when(UTC datetime)}] for ticked items. Raises ReviewError listing bad lines."""
    text = Path(path).read_text("utf-8")
    fm = frontmatter(text)
    if fm.get("status") != "approved":
        return []
    chans = hive_core.config("channels")
    tz, clips, ok = ZoneInfo(chans["schedule"]["timezone"]), set(map(str, fm["clips"] if isinstance(fm.get("clips"), list) else [fm.get("clips")])), set(chans["postiz_platforms"])
    items, errors, cur, fence = [], [], None, None
    for no, line in enumerate(text.splitlines(), 1):
        if fence is not None:
            if line.strip() == "```":
                if cur:
                    cur["copy"] = "\n".join(fence).strip()
                cur, fence = None, None
            else:
                fence.append(line)
            continue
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
    return [{k: it[k] for k in ("clip_id", "platform", "copy", "when")} for it in items]
