"""Karaoke-style ASS captions: one event per word, the active word in the highlight colour."""
from __future__ import annotations


def _bgr(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}&".upper()          # ASS colours are BGR


def _ts(ms: int) -> str:
    cs = round(max(ms, 0) / 10)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _esc(w: str) -> str:
    # ASS has no backslash escape (a backslash starts an override tag), so drop it; braces need \{ \}
    return w.replace("\\", "").replace("{", r"\{").replace("}", r"\}").upper()


def _groups(words: list[dict], max_words: int) -> list[list[dict]]:
    out: list[list[dict]] = []
    for w in words:
        if not w["w"].strip():
            continue
        if out and len(out[-1]) < max_words and w["s"] - out[-1][-1]["e"] <= 600 \
                and not out[-1][-1]["w"].rstrip().endswith((".", "!", "?", "…")):
            out[-1].append(w)
        else:
            out.append([w])
    return out


def ass(words: list[dict], preset: dict, groups: list[list[dict]] | None = None) -> str:
    """`words` = [{"s","e","w"}] ms relative to the clip start; `preset` = config/render_presets.yaml (or just its `captions` block).
    `groups` = the same words already grouped: grouping times that were lengthened for the screen would join other groups."""
    cfg = preset.get("captions", preset)
    hi, white = _bgr(cfg["highlight"]), "&H00FFFFFF&"
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{cfg['font']},{cfg['size']},{white},{white},&H00000000&,&H80000000&,0,0,0,0,100,100,0,0,1,6,2,2,60,60,"
        f"{cfg['bottom_margin']},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    for g in _groups(words, cfg["max_words"]) if groups is None else groups:
        for i, w in enumerate(g):
            end = g[i + 1]["s"] if i + 1 < len(g) else max(w["e"], w["s"] + 200)
            text = " ".join((f"{{\\c{hi}}}{_esc(x['w'].strip())}{{\\c{white}}}" if j == i else _esc(x["w"].strip()))
                            for j, x in enumerate(g))
            lines.append(f"Dialogue: 0,{_ts(w['s'])},{_ts(end)},Default,,0,0,0,,{text}")
    return head + "\n".join(lines) + "\n"
