"""Generated B-roll pool (LTX-2.5 through the local Wan2GP). One model load takes minutes, so clips are made in one batch
ahead of time and the horror style only picks from the pool."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from hive_core import WORK, config

POOL = WORK / "broll"
MIN_COMMIT_GB = 5                # Windows kills random programs when commit runs out; LTX peaks near 40 GB


def pool(channel: str) -> list[Path]:
    return sorted((POOL / channel).glob("*.mp4"))


def free_commit_gb() -> float:
    class S(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in
                    ("phys", "phys_free", "commit", "commit_free", "virt", "virt_free", "ext")]
    s = S()
    s.len = ctypes.sizeof(S)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s))
    return s.commit_free / 2**30


def make(channel: str) -> list[str]:
    """One vertical ~4 s clip per prompt in styles.yaml. Prompts already in the pool are skipped."""
    cfg = config("styles")
    prompts = (cfg.get("broll") or {}).get(channel)
    if not prompts:
        raise ValueError(f"no broll prompts for {channel} in config/styles.yaml")
    dest, wan = POOL / channel, Path(cfg["tools"]["wan2gp"])
    dest.mkdir(parents=True, exist_ok=True)
    have = {p.with_suffix(".txt").read_text("utf-8") for p in pool(channel) if p.with_suffix(".txt").exists()}
    todo = [p for p in prompts if p not in have]
    if not todo:
        return []
    with tempfile.TemporaryDirectory(prefix="hive_broll_", dir=WORK) as d:
        shutil.copy(wan / "wgp_config.json", d)          # a copy, so a headless run never rewrites the owner's settings
        Path(d, "jobs.json").write_text(json.dumps([
            {"model_type": "hive_ltx25_dev_int8", "prompt": p, "resolution": "320x576", "video_length": 97, "num_inference_steps": 30,
             "guidance_phases": 1, "sample_solver": "euler", "guidance_scale": 3.0, "audio_guidance_scale": 7.0, "alt_guidance_scale": 1.0,
             "alt_scale": 0.0, "seed": 100 + i} for i, p in enumerate(todo)]), "utf-8")
        out = Path(d, "out")
        out.mkdir()
        env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        with open(WORK / "broll.log", "w", encoding="utf-8") as log:
            proc = subprocess.Popen([str(wan / ".venv/Scripts/python.exe"), "wgp.py", "--process", str(Path(d, "jobs.json")),
                                     "--output-dir", str(out), "--config", d], cwd=wan, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            try:
                while proc.poll() is None:
                    if free_commit_gb() < MIN_COMMIT_GB:
                        raise MemoryError(f"stopped: less than {MIN_COMMIT_GB} GB of memory left on this PC")
                    time.sleep(2)
            finally:
                if proc.poll() is None:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)   # only the one we started
                    proc.wait(30)
        made = sorted(out.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if proc.returncode or len(made) != len(todo):
            raise RuntimeError(f"Wan2GP made {len(made)} of {len(todo)} clips (exit {proc.returncode}); see {WORK / 'broll.log'}")
        done = []
        for p, prompt in zip(made, todo):
            to = dest / f"ltx_{int(time.time())}_{len(done)}.mp4"
            to.with_suffix(".txt").write_text(prompt, "utf-8")
            shutil.move(p, to)
            done.append(str(to))
        return done


if __name__ == "__main__":
    print(make(sys.argv[1]))
