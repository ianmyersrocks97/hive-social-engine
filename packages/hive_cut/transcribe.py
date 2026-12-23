"""Speech -> words/segments/silences/energy. One decode, one model load, model freed afterwards."""
from __future__ import annotations

import gc
import os
import subprocess
from pathlib import Path

import numpy as np

SR = 16000
ENERGY_MS = 500
MIN_SILENCE_MS = 400
# ponytail: no diarisation (pyannote needs a gated HF token); speaker identity is not known here.
MODELS = [("large-v3-turbo", "cuda", "int8_float16"), ("small.en", "cuda", "int8_float16"), ("small.en", "cpu", "int8")]


def _load_torch():
    """torch ships the CUDA/cuDNN DLLs ctranslate2 needs; import it first and expose its lib dir."""
    try:
        import torch
        lib = Path(torch.__file__).parent / "lib"
        if lib.is_dir() and hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(lib))
        return torch
    except ImportError:
        return None


def decode_audio(path) -> np.ndarray:
    """First audio stream as 16 kHz mono float32."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SR),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def energy(audio: np.ndarray) -> list[float]:
    """RMS per 500 ms in dB, scaled so the 5th..98th percentile maps to 0..1."""
    n = SR * ENERGY_MS // 1000
    bins = len(audio) // n + (1 if len(audio) % n else 0)
    padded = np.pad(audio, (0, bins * n - len(audio)))
    db = 20 * np.log10(np.sqrt((padded.reshape(bins, n) ** 2).mean(axis=1)) + 1e-7)
    lo, hi = np.percentile(db, 5), np.percentile(db, 98)
    return [round(float(v), 3) for v in np.clip((db - lo) / max(hi - lo, 1e-3), 0, 1)]


def silences(words: list[dict], duration_ms: int) -> list[list[int]]:
    """Gaps with no speech >= 400 ms (start, between words, end)."""
    edges = [0] + [t for w in words for t in (w["s"], w["e"])] + [duration_ms]
    return [[a, b] for a, b in zip(edges[0::2], edges[1::2]) if b - a >= MIN_SILENCE_MS]


def join_words(raw) -> list[dict]:
    """Whisper marks a new word with a leading space; "$111" + ",000" without one is a single word."""
    out: list[dict] = []
    for w in raw:
        text = w.word.strip()
        if not text:
            continue
        if out and not w.word[0].isspace() and w.start * 1000 - out[-1]["e"] < 300:
            out[-1].update(e=round(w.end * 1000), w=out[-1]["w"] + text)
        else:
            out.append({"s": round(w.start * 1000), "e": round(w.end * 1000), "w": text, "p": round(float(w.probability), 3)})
    return out


def _run(audio: np.ndarray, name: str, device: str, compute: str):
    from faster_whisper import WhisperModel
    model = WhisperModel(name, device=device, compute_type=compute)
    try:
        segs, _ = model.transcribe(audio, language="en", word_timestamps=True, vad_filter=True,
                                   condition_on_previous_text=False, beam_size=5)
        return list(segs)
    finally:
        del model


def transcribe(path) -> dict:
    torch = _load_torch()
    audio = decode_audio(path)
    duration_ms = int(len(audio) * 1000 / SR)
    segs, err = None, None
    for name, device, compute in MODELS:
        try:
            segs = _run(audio, name, device, compute)
            break
        except RuntimeError as ex:          # CUDA OOM / missing DLL: try the next, smaller or CPU, option
            err = ex
            gc.collect()
            if torch:
                torch.cuda.empty_cache()
    if segs is None:
        raise RuntimeError(f"transcription failed on every model: {err}")
    gc.collect()
    if torch and torch.cuda.is_available():
        torch.cuda.empty_cache()            # LM Studio shares the card
    words = join_words(w for s in segs for w in (s.words or []))
    segments = [{"s": round(s.start * 1000), "e": round(s.end * 1000), "text": s.text.strip()} for s in segs if s.text.strip()]
    return {"words": words, "segments": segments, "silences": silences(words, duration_ms),
            "energy": energy(audio), "duration_ms": duration_ms}
