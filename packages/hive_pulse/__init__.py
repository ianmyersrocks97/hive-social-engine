"""HIVE-Pulse: metrics in, better scoring weights out."""
import json

from hive_core import EMBED_MODEL, embed


def embed_clip(con, clip_id: str) -> None:
    from pgvector import Vector
    c = con.execute("select hook_text, transcript, tags from clips where clip_id = %s", (clip_id,)).fetchone()
    text = c["hook_text"] or c["transcript"][:300] or "(no speech)"
    vec = embed([text + "\ntags: " + ", ".join(c["tags"])])[0]
    con.execute("""insert into clip_embeddings (clip_id, model, hook_text, tags, embedding) values (%s, %s, %s, %s::jsonb, %s)
                   on conflict (clip_id) do update set model = excluded.model, hook_text = excluded.hook_text,
                   tags = excluded.tags, embedding = excluded.embedding""",
                (clip_id, EMBED_MODEL, text, json.dumps(c["tags"]), Vector(vec)))
