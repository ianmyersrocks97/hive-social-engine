"""Pull post metrics at T+1h/24h/7d/30d. Read-only towards every platform. A missing metric stays NULL, never 0."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

from hive_pulse import embed_clip

HORIZONS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}
METRICS = ("views", "avg_view_s", "hold_3s_rate", "likes", "shares", "comments", "link_clicks")
# Postiz labels differ per provider; anything not listed is ignored rather than guessed.
LABELS = {"views": "views", "impressions": "views", "likes": "likes", "favourites": "likes", "shares": "shares",
          "reposts": "shares", "reblogs": "shares", "boosts": "shares", "comments": "comments", "replies": "comments",
          "clicks": "link_clicks", "link clicks": "link_clicks"}


def due(con, now: datetime) -> list[tuple[dict, str]]:
    """(post, horizon) pairs reached, not stored yet, and not more than 2x late."""
    rows = con.execute("""select p.*, coalesce(array_agg(s.horizon) filter (where s.horizon is not null), '{}') have
                          from published_posts p left join engagement_snapshots s using (post_id)
                          where p.status = 'published' and p.published_at is not null group by p.post_id""").fetchall()
    out = []
    for p in rows:
        age = (now - p["published_at"]).total_seconds() / 3600
        out += [(p, h) for h, hours in HORIZONS.items() if h not in p["have"] and hours <= age <= 2 * hours]
    return out


def _rest(path: str, **params):
    import httpx

    from hive_distribute import postiz
    r = httpx.get(f"{postiz.REST}{path}", params=params, headers={"Authorization": postiz.key()}, timeout=60)
    r.raise_for_status()
    return r.json()


def reconcile(con, now: datetime, rest=_rest) -> int:
    """Copy Postiz's own verdict (published / error + platform id) onto our scheduled and uncertain rows."""
    waiting = con.execute("""select post_id, postiz_post_id, scheduled_at from published_posts
                             where status in ('scheduled','uncertain') and postiz_post_id is not null""").fetchall()
    if not waiting:
        return 0
    start = min(w["scheduled_at"] or now for w in waiting) - timedelta(days=1)
    data = rest("/posts", startDate=start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                endDate=(now + timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    seen, n = {p["id"]: p for p in data.get("posts", [])}, 0
    for w in waiting:
        p = seen.get(w["postiz_post_id"])
        if p and p.get("state") == "PUBLISHED":
            con.execute("""update published_posts set status = 'published', platform_post_id = %s,
                           published_at = coalesce(published_at, %s) where post_id = %s""",
                        (p.get("releaseId"), datetime.fromisoformat(p["publishDate"].replace("Z", "+00:00")), w["post_id"]))
            n += 1
        elif p and p.get("state") == "ERROR":
            # Postiz can report ERROR after the platform took the post: a person checks, nothing re-sends it
            con.execute("update published_posts set status = 'uncertain' where post_id = %s", (w["post_id"],))
    return n


def youtube(post: dict) -> dict | None:
    """videos.list statistics through the studio's existing token helper; the token never enters this process."""
    from hive_distribute.postiz import MOM_DIR, MOM_PY
    if not post["platform_post_id"]:
        return None
    code = ("import sys,json;from mom_pipeline.distribution import LiveSource;"
            "print(json.dumps(LiveSource().youtube(sys.argv[1],[sys.argv[2]]).get(sys.argv[2],{}).get('statistics',{})))")
    r = subprocess.run([MOM_PY, "-c", code, post["integration_id"], post["platform_post_id"]],
                       cwd=MOM_DIR, capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise RuntimeError("youtube metrics unavailable: " + (r.stderr.strip().splitlines() or ["?"])[-1][:200])
    s = json.loads(r.stdout or "{}")
    got = {k: int(s[v]) for k, v in (("views", "viewCount"), ("likes", "likeCount"), ("comments", "commentCount")) if v in s}
    return got or None


def postiz_analytics(post: dict, rest=_rest) -> dict | None:
    """Sum of Postiz's daily series per known label."""
    if not post["postiz_post_id"]:
        return None
    got = {}
    for series in rest(f"/analytics/post/{post['postiz_post_id']}", date=30) or []:
        name = LABELS.get(str(series.get("label", "")).strip().lower())
        points = [p.get("total") for p in series.get("data", []) if p.get("total") not in (None, "")]
        if name and points and name not in got:
            got[name] = int(sum(float(x) for x in points))
    return got or None


SOURCES = {"youtube": youtube, "default": postiz_analytics}


def collect(con, now: datetime | None = None, sources: dict | None = None, reconcile_first: bool = True) -> dict:
    now, sources = now or datetime.now(timezone.utc), sources or SOURCES
    out = {"reconciled": reconcile(con, now) if reconcile_first else 0, "stored": 0, "unavailable": 0, "errors": []}
    for c in con.execute("""select distinct p.clip_id from published_posts p left join clip_embeddings e using (clip_id)
                            where e.clip_id is null and p.status in ('scheduled','published')""").fetchall() if reconcile_first else []:
        try:       # LM Studio may have been off when the post was scheduled
            embed_clip(con, c["clip_id"])
        except Exception as ex:
            out["errors"].append(f"embedding {c['clip_id']}: {type(ex).__name__}")
    for post, horizon in due(con, now):
        name = post["platform"] if post["platform"] in sources else "default"
        try:
            m = sources[name](post)
        except Exception as ex:   # retried next pass, inside the 2x window
            out["errors"].append(f"post {post['post_id']} {horizon}: {ex}"[:300])
            continue
        if not m:
            out["unavailable"] += 1
            continue
        con.execute(f"""insert into engagement_snapshots (post_id, horizon, captured_at, source, {', '.join(METRICS)})
                        values (%s, %s, %s, %s, {', '.join(['%s'] * len(METRICS))}) on conflict do nothing""",
                    (post["post_id"], horizon, now, name, *(m.get(k) for k in METRICS)))
        out["stored"] += 1
    return out


def make_app():
    from fastapi import FastAPI, HTTPException, Request

    from hive_core import connect
    app = FastAPI(title="HIVE-Pulse")

    @app.middleware("http")
    async def loopback_only(req: Request, nxt):
        from fastapi.responses import JSONResponse
        if req.url.hostname not in ("127.0.0.1", "localhost") or "origin" in req.headers:
            return JSONResponse({"detail": "loopback only"}, 403)
        return await nxt(req)

    @app.get("/health")
    def health():
        with connect() as con:
            return {"ok": con.execute("select 1 one").fetchone()["one"] == 1}

    @app.get("/analytics")
    def analytics(limit: int = 100):
        with connect() as con:
            return con.execute("""select p.post_id, p.clip_id, p.platform, s.* from engagement_snapshots s
                                  join published_posts p using (post_id) order by captured_at desc limit %s""",
                               (max(1, min(limit, 1000)),)).fetchall()

    @app.post("/collect")
    def run():
        try:
            with connect() as con:
                return collect(con)
        except Exception as ex:
            raise HTTPException(502, type(ex).__name__) from ex
    return app
