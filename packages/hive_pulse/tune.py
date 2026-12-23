"""Closed loop: what performed -> new scoring weights for hive_cut. The maths is pure; IO is at the bottom."""
from __future__ import annotations

import copy
import math
import os
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import yaml

import hive_core

MIN_CLIPS, MAX_STEP, FLOOR, TAG_CLAMP, MIN_SIDE = 10, 0.20, 0.02, 0.10, 3


def _ranks(xs: list[float]) -> list[float]:
    """Average ranks scaled 0..1 (ties share)."""
    order, out, i = sorted(range(len(xs)), key=xs.__getitem__), [0.5] * len(xs), 0
    while i < len(xs):
        j = i
        while j + 1 < len(xs) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in order[i:j + 1]:
            out[k] = (i + j) / 2 / max(1, len(xs) - 1)
        i = j + 1
    return out


def _spearman(a: list[float], b: list[float]) -> float:
    a, b = _ranks(a), _ranks(b)
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb) if va and vb else 0.0


def outcomes(rows: list[dict]) -> dict[str, float]:
    """clip_id -> 0..1. Each metric is ranked only against the same platform and horizon, then averaged."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["platform"], r["horizon"]), []).append(r)
    scores: dict[str, list[float]] = {}
    for g in groups.values():
        if len(g) < 3:      # a percentile among one or two posts means nothing
            continue
        def eng(r):
            return (None if not r["views"] or all(r[k] is None for k in ("likes", "shares", "comments"))
                    else sum(r[k] or 0 for k in ("likes", "shares", "comments")) / r["views"])
        for fn, weight in ((lambda r: None if r["views"] is None else math.log1p(r["views"]), 2),
                           (lambda r: r["hold_3s_rate"], 1), (eng, 1)):
            have = [(r["clip_id"], fn(r)) for r in g if fn(r) is not None]
            if len(have) >= 3:
                for (cid, _), rank in zip(have, _ranks([v for _, v in have])):
                    scores.setdefault(cid, []).extend([rank] * weight)
    return {c: sum(v) / len(v) for c, v in scores.items()}


def performance(con, since: datetime | None = None) -> list[dict]:
    """One row per clip, best first, from the latest horizon of each post. `since` keeps a retune from counting old evidence twice."""
    rows = con.execute("""select distinct on (p.post_id) p.clip_id, p.platform, s.horizon, s.views, s.hold_3s_rate,
                                 s.likes, s.shares, s.comments
                          from published_posts p join engagement_snapshots s using (post_id)
                          where %s::timestamptz is null or s.captured_at > %s
                          order by p.post_id, s.captured_at desc""", (since, since)).fetchall()
    out = outcomes(rows)
    clips = con.execute("select clip_id, title, hook_text, features, tags from clips where clip_id = any(%s)",
                        (list(out),)).fetchall()
    return sorted(({**c, "outcome": out[c["clip_id"]]} for c in clips), key=lambda c: -c["outcome"])


def deciles(perf: list[dict]) -> tuple[list[dict], list[dict]]:
    ranked = sorted(perf, key=lambda c: -c["outcome"])
    k = min(max(MIN_SIDE, len(ranked) // 10), len(ranked) // 2)
    return ranked[:k], ranked[len(ranked) - k:]


def retune(perf: list[dict], cfg: dict) -> dict:
    """PURE. Same cfg back when there is not enough evidence."""
    new = copy.deepcopy(cfg)
    if len(perf) < MIN_CLIPS:
        return new
    out = [c["outcome"] for c in perf]
    w = {f: max(FLOOR, v * (1 + MAX_STEP * _spearman([c["features"].get(f, 0.0) for c in perf], out)))
         for f, v in cfg["weights"].items()}
    new["weights"] = {f: round(v / sum(w.values()), 4) for f, v in w.items()}
    top, bottom = deciles(perf)
    bias = dict(cfg.get("tag_bias") or {})
    for tag in {t for c in top + bottom for t in c["tags"]}:
        diff = sum(tag in c["tags"] for c in top) / len(top) - sum(tag in c["tags"] for c in bottom) / len(bottom)
        bias[tag] = round(max(-TAG_CLAMP, min(TAG_CLAMP, 0.7 * bias.get(tag, 0.0) + 0.05 * diff)), 4)
    new["tag_bias"] = {t: b for t, b in sorted(bias.items()) if abs(b) >= 0.005}
    return new


def save(cfg: dict, now: datetime) -> None:
    path = hive_core.CONFIG / "scoring_weights.yaml"
    old = path.read_text("utf-8")
    header = "".join(line + "\n" for line in old.splitlines() if line.startswith("#"))
    path.with_name("scoring_weights.prev.yaml").write_text(old, "utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(header + yaml.safe_dump({**cfg, "version": cfg["version"] + 1, "updated_at": now.isoformat()},
                                           sort_keys=False), "utf-8")
    os.replace(tmp, path)


def report(con, perf: list[dict], old: dict, new: dict, day: date):
    top, bottom = deciles(perf) if perf else ([], [])
    changed = old["weights"] != new["weights"] or old.get("tag_bias") != new.get("tag_bias")
    note = (f"Only {len(perf)} clips measured since the last change; {MIN_CLIPS} are needed, so the weights were left alone."
            if len(perf) < MIN_CLIPS else
            f"{len(perf)} measured clips. " + ("Small sample: treat this as a hint." if len(perf) < 50 else "Reasonable sample."))
    lines = ["---", f"date: {day}", f"clips: {len(perf)}", f"weights_changed: {str(changed).lower()}", "---", "",
             f"# HIVE-Pulse {day}", "", note, "", "## Weights", "", "| signal | old | new |", "|---|---|---|"]
    lines += [f"| {f} | {old['weights'][f]:.3f} | {new['weights'][f]:.3f} |" for f in old["weights"]]
    lines += [f"| tag {t} | {(old.get('tag_bias') or {}).get(t, 0):+.3f} | {(new.get('tag_bias') or {}).get(t, 0):+.3f} |"
              for t in sorted(set(old.get("tag_bias") or {}) | set(new.get("tag_bias") or {}))]
    for name, group in (("Top", top), ("Bottom", bottom)):
        lines += ["", f"## {name}", ""]
        for c in group:
            lines.append(f"- **{c['title']}** ({c['outcome']:.2f}): {c['hook_text'][:120]}")
            if name == "Top":
                near = con.execute("""select c.title, 1 - (e.embedding <=> me.embedding) sim from clip_embeddings me
                                      join clip_embeddings e on e.clip_id <> me.clip_id join clips c on c.clip_id = e.clip_id
                                      where me.clip_id = %s order by e.embedding <=> me.embedding limit 3""", (c["clip_id"],))
                lines += [f"  - similar hook: {n['title']} ({n['sim']:.2f})" for n in near.fetchall()]
    path = hive_core.VAULT_QUEUE / "pulse" / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return path


def due(now: datetime) -> bool:
    """Mondays, once: the report file is the marker."""
    local = now.astimezone(ZoneInfo(hive_core.config("channels")["schedule"]["timezone"]))
    return local.weekday() == 0 and not (hive_core.VAULT_QUEUE / "pulse" / f"{local.date()}.md").exists()


def weekly(con, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    old = hive_core.config("scoring_weights")
    since = old.get("updated_at")
    perf = performance(con, datetime.fromisoformat(since) if isinstance(since, str) else since)
    new = retune(perf, old)
    if new != old:
        save(new, now)
    day = now.astimezone(ZoneInfo(hive_core.config("channels")["schedule"]["timezone"])).date()
    return {"clips": len(perf), "changed": new != old, "report": str(report(con, perf, old, new, day)), "weights": new["weights"]}
