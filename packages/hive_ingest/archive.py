"""Archive source videos to Google Drive (verified by size + md5) and evict the local copy safely."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from hive_core import STAGING

REMOTE_ROOT = "gdrive-archive:hive-social/raw/"


class ArchiveError(RuntimeError):
    """Archive or eviction refused / failed. Nothing was deleted."""


def run_rclone(args: list[str]) -> str:
    """Default rclone call: stdout text. Tests inject a fake with the same signature."""
    return subprocess.run(["rclone", *args], check=True, capture_output=True, text=True, timeout=7200).stdout


def md5_of(path: str | Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _asset(con, asset_id: str) -> dict:
    row = con.execute("select * from media_assets where asset_id=%s", (asset_id,)).fetchone()
    if not row:
        raise ArchiveError(f"unknown asset {asset_id}")
    return row


def _remote_matches(remote: str, local: str | Path, rclone) -> bool:
    """True only if the remote object exists with the same size AND md5 as the local file right now."""
    try:
        entries = json.loads(rclone(["lsjson", "--hash", remote]) or "[]")
    except (ValueError, subprocess.SubprocessError, OSError):
        return False
    if len(entries) != 1 or entries[0].get("IsDir"):
        return False
    hashes = {k.lower(): v for k, v in (entries[0].get("Hashes") or {}).items()}
    return (entries[0].get("Size") == os.path.getsize(local)
            and bool(hashes.get("md5")) and hashes["md5"].lower() == md5_of(local))


def archive(con, asset_id: str, rclone=run_rclone) -> dict:
    row = _asset(con, asset_id)
    if row["status"] == "cutting":
        raise ArchiveError("asset is being cut right now")
    local = row["local_path"]
    if not local or not os.path.isfile(local):
        raise ArchiveError("local file is gone; nothing to archive")
    remote = f"{REMOTE_ROOT}{row['channel']}/{asset_id}_{row['source_name']}"
    rclone(["copyto", str(local), remote])
    if not _remote_matches(remote, local, rclone):
        raise ArchiveError(f"remote size/md5 does not match local for {remote}")
    return con.execute("update media_assets set cloud_uri=%s, status='archived' where asset_id=%s returning *",
                       (remote, asset_id)).fetchone()


def evict(con, asset_id: str, rclone=run_rclone) -> dict:
    """Delete the local video. Every guard must pass; any doubt raises ArchiveError and deletes nothing."""
    row = _asset(con, asset_id)
    local, cloud = row["local_path"], row["cloud_uri"]
    if not cloud or not cloud.startswith(REMOTE_ROOT):
        raise ArchiveError("no verified cloud_uri")
    if not local:
        raise ArchiveError("no local file to evict")
    if ".." in Path(local).parts:
        raise ArchiveError("path contains '..'")
    if os.path.islink(local) or (hasattr(os.path, "isjunction") and os.path.isjunction(local)):
        raise ArchiveError("path is a link")
    real, root = Path(os.path.realpath(local)), Path(os.path.realpath(STAGING))   # resolves symlinks and junctions
    if root == real or root not in real.parents:
        raise ArchiveError(f"{real} is outside staging")
    if not real.is_file():
        raise ArchiveError("not a regular file")
    busy = con.execute("select 1 from clips where asset_id=%s and status in "
                       "('candidate','rendered','pending','approved') limit 1", (asset_id,)).fetchone()
    if busy:
        raise ArchiveError("clips of this asset are still in flight")
    if not _remote_matches(cloud, real, rclone):
        raise ArchiveError("remote copy failed re-verification")
    real.unlink()
    return con.execute("update media_assets set local_path=NULL, status='evicted' where asset_id=%s returning *",
                       (asset_id,)).fetchone()
