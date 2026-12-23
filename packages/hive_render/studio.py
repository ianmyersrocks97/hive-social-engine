"""Studio lane: DaVinci Resolve Studio (scripting API) does the reframe + grade, then fast.encode burns captions + loudnorm."""
from __future__ import annotations

import glob
import os
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from hive_render import fast

API = "C:/ProgramData/Blackmagic Design/DaVinci Resolve/Support/Developer/Scripting"
LIB = "C:/Program Files/Blackmagic Design/DaVinci Resolve/fusionscript.dll"
EXE = "C:/Program Files/Blackmagic Design/DaVinci Resolve/Resolve.exe"


def _running() -> bool:
    return "Resolve.exe" in subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/NH"], capture_output=True, text=True).stdout


def _connect(proc: subprocess.Popen, timeout: int = 180):
    os.environ.update(RESOLVE_SCRIPT_API=API, RESOLVE_SCRIPT_LIB=LIB)
    sys.path.append(f"{API}/Modules")
    import DaVinciResolveScript as dvr
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"Resolve exited early with code {proc.returncode}")
        if (r := dvr.scriptapp("Resolve")):
            return r
        time.sleep(2)
    raise RuntimeError(f"Resolve did not accept a scripting connection within {timeout} s")


def _fps_str(fps: float) -> str:
    return str(round(fps)) if abs(fps - round(fps)) < 0.01 else f"{fps:.3f}".rstrip("0")


def _grade(resolve, project, tl, items, st: dict) -> None:
    """Optional LUT / Fusion title / Fairlight preset. A configured asset that cannot be applied is an error."""
    if st.get("lut"):
        if not Path(st["lut"]).is_file():
            raise FileNotFoundError(f"studio.lut not found: {st['lut']}")
        for it in items:
            if not it.SetLUT(1, st["lut"]):
                raise RuntimeError(f"Resolve refused LUT {st['lut']}")
    if st.get("fusion_title") and not tl.InsertFusionTitleIntoTimeline(st["fusion_title"]):
        raise RuntimeError(f"Fusion title not found in the Effects library: {st['fusion_title']}")
    if st.get("fairlight_preset") and not resolve.ApplyFairlightPresetToCurrentTimeline(st["fairlight_preset"]):
        raise RuntimeError(f"Fairlight preset not found or not applied: {st['fairlight_preset']}")


def _resolve_render(resolve, otio_path, tl: dict, st: dict, workdir: str, name: str) -> str:
    start, end = tl["source_range_ms"]
    dur_ms, fps = end - start, float(tl["asset"]["fps"])
    pm = resolve.GetProjectManager()
    if "studio" not in (resolve.GetProductName() or "").lower():
        raise RuntimeError(f"DaVinci Resolve Studio is required, found {resolve.GetProductName()!r}")
    inherited = {}
    if st.get("template_project"):
        t = pm.LoadProject(st["template_project"])
        if not t:
            raise RuntimeError(f"studio.template_project not found: {st['template_project']}")
        inherited = t.GetSetting() or {}
        pm.CloseProject(t)
    project = pm.CreateProject(name)
    if not project:
        raise RuntimeError(f"could not create Resolve project {name}")
    for k, v in inherited.items():
        if not k.startswith(("timeline", "video")):
            project.SetSetting(k, v)       # best effort: read-only keys just return False
    for k, v in {"timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920", "timelineFrameRate": _fps_str(fps),
                 "timelinePlaybackFrameRate": _fps_str(fps)}.items():
        project.SetSetting(k, v)
    mp = project.GetMediaPool()
    imported = mp.ImportTimelineFromFile(str(otio_path), {"timelineName": "import", "importSourceClips": True})
    items = imported.GetItemListInTrack("video", 1) if imported else []
    if not items or not items[0].GetMediaPoolItem():
        raise RuntimeError("Resolve could not import the OTIO (no media on V1); is the source file still on disk?")
    media = items[0].GetMediaPoolItem()

    # one timeline item per shot, because the API has no keyframes: zoom to fill the height, pan to the median centre
    cuts = fast.shots(tl["reframe"])
    bounds = [0] + [run[0][0] for run in cuts[1:]] + [dur_ms]
    frame = lambda ms: round(ms * fps / 1000)                                    # noqa: E731
    base = frame(start)
    infos = [{"mediaPoolItem": media, "startFrame": base + frame(a), "endFrame": base + frame(b) - 1}
             for a, b in zip(bounds, bounds[1:])]
    final = mp.CreateEmptyTimeline(f"{name}_tl")
    project.SetCurrentTimeline(final)
    for k, v in {"useCustomSettings": "1", "timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920",
                 "timelineFrameRate": _fps_str(fps)}.items():
        final.SetSetting(k, v)
    placed = mp.AppendToTimeline(infos)
    if not placed or len(placed) != len(infos):
        raise RuntimeError(f"Resolve placed {len(placed or [])} of {len(infos)} shots on the timeline")
    probed = fast.probe(tl["asset"]["local_path"])
    src_w, src_h = probed["w"], probed["h"]
    zoom = 1920 / (1080 * src_h / src_w)                                          # fit-to-width image -> fill the 1920 height
    disp_w = 1080 * zoom
    for it, run in zip(placed, cuts):
        cx = statistics.median(x for _, x in run)
        pan = (0.5 - cx) * disp_w
        pan = max(-(disp_w - 1080) / 2, min((disp_w - 1080) / 2, pan))
        for prop, val in (("ZoomX", zoom), ("ZoomY", zoom), ("Pan", pan)):
            if not it.SetProperty(prop, val):
                raise RuntimeError(f"Resolve refused {prop}={val}")
    _grade(resolve, project, final, placed, st)

    if not project.SetCurrentRenderFormatAndCodec(st["render_format"], st["render_codec"]):
        raise RuntimeError(f"Resolve has no {st['render_format']}/{st['render_codec']}; codecs: {project.GetRenderCodecs(st['render_format'])}")
    project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": workdir, "CustomName": "raw", "ExportVideo": True,
                               "ExportAudio": True, "FormatWidth": 1080, "FormatHeight": 1920})
    job = project.AddRenderJob()
    if not job or not project.StartRendering(job):
        raise RuntimeError("Resolve would not start the render job")
    end_by = time.time() + max(300, 30 * dur_ms / 1000)
    while project.IsRenderingInProgress():
        if time.time() > end_by:
            project.StopRendering()
            raise TimeoutError("Resolve render timed out")
        time.sleep(1)
    status = project.GetRenderJobStatus(job)
    out = glob.glob(f"{workdir}/raw.*")
    if status.get("JobStatus") != "Complete" or not out:
        raise RuntimeError(f"Resolve render did not complete: {status}")
    return out[0]


def render(otio_path, out_path, preset: dict) -> Path:
    if _running():
        raise RuntimeError("DaVinci Resolve is already running (someone may be using it); not touching it")
    from hive_cut import timeline
    tl = timeline.read_otio(otio_path)
    st = preset["studio"]
    name = f"hive_{uuid.uuid4().hex[:8]}"
    proc = subprocess.Popen([EXE, "-nogui"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    resolve = pm = None
    try:
        with tempfile.TemporaryDirectory(prefix="hive_studio_") as d:
            resolve = _connect(proc)
            pm = resolve.GetProjectManager()
            raw = _resolve_render(resolve, otio_path, tl, st, d, name)
            return fast.encode(["-i", raw], "", tl["words"], preset, out_path, tl["source_range_ms"][1] - tl["source_range_ms"][0])
    finally:
        _shut(proc, resolve, pm, name)


def _shut(proc, resolve, pm, name: str) -> None:
    """Remove our project and quit the Resolve we started, unless a person has since opened their own project in it."""
    try:
        cur = pm.GetCurrentProject() if pm else None
        if cur and not cur.GetName().startswith(("hive_", "Untitled Project")):
            print(f"Resolve now has {cur.GetName()!r} open: someone is using it, so it stays running (delete {name} by hand)", file=sys.stderr)
            return
        if pm:
            pm.CloseProject(cur)
            pm.DeleteProject(name)
        if resolve:
            resolve.Quit()
    except Exception:
        pass
    try:
        proc.wait(30)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)    # only the Resolve we started
