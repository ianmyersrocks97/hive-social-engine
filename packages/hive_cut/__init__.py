"""Cut lane: transcribe + scene-detect a recording, pick and rank clip windows, write one OTIO per clip."""
from __future__ import annotations

import json
import os
from pathlib import Path

from hive_core import OUT, WORK, config

__all__ = ["cut", "rescore"]


def _cache(asset: dict, name: str, make):
    f = WORK / "work" / asset["asset_id"] / f"{name}.json"
    if f.exists():
        return json.loads(f.read_text("utf-8"))
    value = make()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(value), "utf-8")
    os.replace(tmp, f)
    return value


def _inputs(asset: dict, make: bool) -> tuple[dict, list[int], dict]:
    """Transcript, scene cuts, LLM judgement cache. make=False -> cached values only (rescore)."""
    def need(name):
        if not (WORK / "work" / asset["asset_id"] / f"{name}.json").exists():
            raise FileNotFoundError(f"no cached {name} for {asset['asset_id']}: run cut() first")
    if make:
        from . import transcribe, visual
        tr = _cache(asset, "transcript", lambda: transcribe.transcribe(asset["local_path"]))
        cuts = _cache(asset, "scenes", lambda: visual.scenes(asset["local_path"]))
    else:
        need("transcript"), need("scenes")
        tr, cuts = (json.loads((WORK / "work" / asset["asset_id"] / f"{n}.json").read_text("utf-8")) for n in ("transcript", "scenes"))
    f = WORK / "work" / asset["asset_id"] / "llm.json"
    return tr, cuts, json.loads(f.read_text("utf-8")) if f.exists() else {}


def _save_llm(asset: dict, cache: dict) -> None:
    f = WORK / "work" / asset["asset_id"] / "llm.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cache), "utf-8")


def _rank(asset: dict, weights_cfg: dict, make: bool) -> tuple[list[dict], dict, list[int]]:
    from . import score
    tr, cuts, llm = _inputs(asset, make)
    markers = asset["markers"] or []
    wins = score.candidates(tr, cuts, markers, asset["duration_ms"])
    ranked = score.score(wins, tr, cuts, markers, weights_cfg, llm_cache=llm)
    _save_llm(asset, llm)
    return ranked, tr, cuts


def _asset(con, asset_id: str) -> dict:
    row = con.execute("select * from media_assets where asset_id = %s", (asset_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown asset {asset_id}")
    return row


def rescore(con, asset_id: str, weights_cfg: dict) -> list[dict]:
    """Rank again from the cached transcript, scenes and LLM judgements. No GPU, no LLM, no database writes."""
    return _rank(_asset(con, asset_id), weights_cfg, make=False)[0]


def cut(con, asset_id: str, n: int = 5) -> list[dict]:
    from psycopg.types.json import Jsonb
    from . import timeline, visual
    asset = _asset(con, asset_id)
    con.execute("update media_assets set status = 'cutting', error = null where asset_id = %s", (asset_id,))
    try:
        if not asset["local_path"] or not Path(asset["local_path"]).exists():
            raise FileNotFoundError(f"source file is gone: {asset['local_path']}")
        ranked, tr, cuts = _rank(asset, config("scoring_weights"), make=True)
        pressed = [r for r in ranked if "clip_now" in r["tags"]]      # a person's button press beats any score
        ranked = pressed + [r for r in ranked if r not in pressed]
        n = max(n, min(len(pressed), 20))
        picked: list[dict] = []
        for r in ranked:
            span = r["end_ms"] - r["start_ms"]
            if r in pressed or all(max(0, min(r["end_ms"], p["end_ms"]) - max(r["start_ms"], p["start_ms"])) < 0.2 * min(span, p["end_ms"] - p["start_ms"])
                   for p in picked):
                picked.append(r)
            if len(picked) == n:
                break
        rows = []
        for r in picked:
            s, e = r["start_ms"], r["end_ms"]
            clip_id = f"{asset_id}-{s}-{e}"
            old = con.execute("select * from clips where clip_id = %s", (clip_id,)).fetchone()
            if old and (old["start_ms"], old["end_ms"]) != (s, e):
                rows.append(old)          # a person trimmed this one: a second cut of the recording must not undo that
                continue
            words = [dict(w, s=w["s"] - s, e=w["e"] - s) for w in tr["words"] if s <= w["s"] < e]
            fit = visual.reframe(asset["local_path"], s, e, cuts)
            otio_path = timeline.write_otio(
                {"clip_id": clip_id, "start_ms": s, "end_ms": e, "title": r["title"], "tags": r["tags"], "hook_text": r["hook_text"],
                 "final_score": r["final_score"]},
                {"asset_id": asset_id, "local_path": asset["local_path"], "duration_ms": asset["duration_ms"]},
                fit, words, OUT / asset_id / f"{clip_id}.otio")
            rows.append(con.execute(
                """insert into clips (clip_id, asset_id, start_ms, end_ms, hook_score, pacing_score, final_score, features, tags,
                                      title, platform_fit, transcript, hook_text, otio_path)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (clip_id) do update set hook_score = excluded.hook_score, pacing_score = excluded.pacing_score,
                     final_score = excluded.final_score, features = excluded.features, tags = excluded.tags, title = excluded.title,
                     platform_fit = excluded.platform_fit, transcript = excluded.transcript, hook_text = excluded.hook_text,
                     otio_path = excluded.otio_path
                   returning *""",
                (clip_id, asset_id, s, e, r["hook_score"], r["pacing_score"], r["final_score"], Jsonb(r["features"]), Jsonb(r["tags"]),
                 r["title"], Jsonb(r["platform_fit"]), r["transcript"], r["hook_text"], otio_path)).fetchone())
        con.execute("update media_assets set status = 'cut' where asset_id = %s", (asset_id,))
        return rows
    except Exception as ex:
        con.execute("update media_assets set status = 'failed', error = %s where asset_id = %s", (f"cut: {ex}"[:500], asset_id))
        raise
