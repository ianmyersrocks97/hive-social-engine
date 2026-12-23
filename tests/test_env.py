"""Gate 0: the real machine can run the engine. pytest -m live tests/test_env.py"""
import subprocess
import time

import pytest

pytestmark = pytest.mark.live


def test_cuda_128():
    import ctranslate2
    import torch
    assert torch.version.cuda == "12.8" and torch.cuda.is_available()
    assert (torch.ones(8, device="cuda") * 2).sum().item() == 16   # kernels exist for this card
    assert ctranslate2.get_cuda_device_count() >= 1


def test_nvenc_faster_than_realtime(tmp_path):
    t = time.time()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=20:size=1080x1920:rate=30",
                    "-c:v", "h264_nvenc", str(tmp_path / "a.mp4")], check=True)
    assert time.time() - t < 20


def test_postiz_mcp():
    from hive_distribute import postiz
    assert postiz.health()


def test_database():
    from hive_core import connect
    with connect() as con:
        names = {r["tablename"] for r in con.execute("select tablename from pg_tables where schemaname = 'public'")}
        assert {"media_assets", "clips", "published_posts", "engagement_snapshots", "clip_embeddings"} <= names
        assert con.execute("select '[1,2]'::vector <=> '[1,2]'::vector d").fetchone()["d"] == 0


def test_local_models():
    from hive_core import embed
    assert len(embed(["hello"])[0]) == 768
