"""Shared paths, config, database and local-model access for every hive-social package."""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
for _line in (ROOT / ".env").read_text("utf-8").splitlines() if (ROOT / ".env").exists() else []:
    _k, _eq, _v = _line.partition("=")
    if _eq and not _k.lstrip().startswith("#"):
        os.environ.setdefault(_k.strip(), _v.strip())

WORK = Path(os.environ.get("HIVE_WORK", "C:/hive-social"))            # NVMe
STAGING, OUT = WORK / "staging", WORK / "out"
VAULT_QUEUE = Path(os.environ.get("HIVE_VAULT_QUEUE", "D:/MIcroMillionaire/06 - Streaming & Content/SocialQueue"))
CONFIG = Path(os.environ.get("HIVE_CONFIG", ROOT / "config"))
LLM_URL = os.environ.get("HIVE_LLM_URL", "http://127.0.0.1:1234/v1")
LLM_MODEL = os.environ.get("HIVE_LLM_MODEL", "openai/gpt-oss-20b")
EMBED_MODEL = "text-embedding-nomic-embed-text-v1.5"


def config(name: str) -> dict:
    return yaml.safe_load((CONFIG / f"{name}.yaml").read_text("utf-8"))


def connect():
    """Autocommit psycopg connection with dict rows; use `with con.transaction():` for multi-step writes."""
    import psycopg
    from pgvector.psycopg import register_vector
    from psycopg.rows import dict_row
    con = psycopg.connect(os.environ["HIVE_DB_URL"], autocommit=True, row_factory=dict_row, connect_timeout=10)
    register_vector(con)
    return con


@contextmanager
def gpu(con):
    """One heavy job at a time across the daemon, the CLI and every MCP client. Postgres frees it if the holder dies."""
    con.execute("select pg_advisory_lock(7301)")
    try:
        yield
    finally:
        con.execute("select pg_advisory_unlock(7301)")


def migrate() -> list[str]:
    import psycopg
    done = []
    with psycopg.connect(os.environ["HIVE_DB_URL"], autocommit=True) as con:
        for f in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
            con.execute(f.read_text("utf-8"))   # every migration is idempotent
            done.append(f.name)
    return done


class LLMError(RuntimeError):
    pass


def chat_json(system: str, user: str, schema: dict, *, max_tokens: int = 3000, tries: int = 3) -> dict:
    """One structured reply from the local model. Raises LLMError after `tries`; callers must have a fallback."""
    import httpx
    err = None
    for n in range(tries):
        try:
            r = httpx.post(f"{LLM_URL}/chat/completions", timeout=300, json={
                "model": LLM_MODEL, "temperature": 0.2 + 0.2 * n, "max_tokens": max_tokens, "reasoning_effort": "low",
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": schema}}})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"]
            out = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()).strip())
            missing = [k for k in schema.get("required", []) if k not in out]
            if missing:
                raise ValueError(f"missing {missing}")
            return out
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as ex:
            err = ex
    raise LLMError(f"local model gave no usable JSON: {err}")


def embed(texts: list[str], kind: str = "search_document") -> list[list[float]]:
    """768-d Nomic embeddings. Nomic needs the task prefix."""
    import httpx
    r = httpx.post(f"{LLM_URL}/embeddings", timeout=120,
                   json={"model": EMBED_MODEL, "input": [f"{kind}: {t}" for t in texts]})
    r.raise_for_status()
    return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
