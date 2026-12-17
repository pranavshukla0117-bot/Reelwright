"""backend/video.py - ComfyUI text-to-video integration (stdlib only).

Public API
    generate_video(storyboard, job_id) -> list[str]   ordered clip paths (blocking)
    import_clips(job_id, paths, storyboard=None)       import manual .mp4 scene clips (no ComfyUI)
    get_job_status(job_id) / cancel_job(job_id)        progress tracking
    check_environment() / list_available_models()      verified-installed checks
    resolve_dimensions(settings, multiple)             shared sizing helper

Environment
    COMFYUI_URL              default http://127.0.0.1:8188
    COMFYUI_WORKFLOW_CONFIG  path to a JSON config (REQUIRED, never auto-generated)
    VIDEO_OUTPUT_DIR         default ./storage/jobs   (clips: <dir>/<job_id>/clips/)
    FFPROBE_BIN              default ffprobe

No node IDs, checkpoints or models are hardcoded. You export a workflow from ComfyUI
("Save (API Format)") and map its inputs in the config. Placeholders below are NOT real IDs:

{
  "default_model": "<name>",
  "models": {
    "<name>": {
      "text":      {"file": "<api_workflow.json>",
                    "bindings": {"prompt": ["<node_id>", "<input>"],
                                 "width": [...], "height": [...], "frames": [...],
                                 "negative_prompt": [...], "fps": [...],
                                 "seed": [...], "filename_prefix": [...]}},
      "reference": {"file": "...", "bindings": {..., "reference_image": [...]}},  # optional
      "fps": 24, "frame_multiple": 4, "frame_offset": 1,      # frames = k*multiple+offset
      "min_frames": 25, "max_frames": 121, "dimension_multiple": 32,
      "output_node": "<node_id>",       # optional; else any video file output is used
      "max_pixels": 921600, "timeout_seconds": 1800,
      "default_negative_prompt": "", "max_retries": 2
    }
  }
}
Required bindings: prompt, width, height, frames. Relative file paths resolve against the
config's folder. A model is only reported available if ComfyUI's /object_info confirms every
node class and every checkpoint/model name used by the workflow.

Storyboard (from Claude 2)
{"settings": {"model", "aspect_ratio": "16:9|9:16|1:1|custom", "resolution": 480 (short side),
              "width", "height", "custom_width", "custom_height", "custom_aspect_ratio",
              "fps", "style", "seed", "duration", "negative_prompt"},
 "characters": {"Name": {"description": str, "reference_image": path}},
 "scenes": [{"prompt", "duration", "characters": [names], "reference_image", "negative_prompt",
             "seed", "style"}]}
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import mimetypes
import os
import random
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib import error, parse, request

log = logging.getLogger("video")

MIN_TOTAL_SECONDS, MAX_TOTAL_SECONDS = 5.0, 60.0
VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
REQUIRED_BINDINGS = ("prompt", "width", "height", "frames")
RETRYABLE = {"generation_failed", "generation_timeout", "no_video_output", "clip_invalid", "download_failed"}
POLL_SECONDS = 2.0

STYLE_PRESETS = {
    "roblox": "Roblox game style, blocky plastic characters, low-poly 3D render",
    "anime": "anime style, cel shaded, vibrant colors, 2D hand-drawn animation",
    "animals": "animals in natural motion, detailed fur and feathers, wildlife cinematography",
    "ai_humans": "realistic human characters, natural skin and expressions, cinematic lighting",
    "minecraft": "Minecraft style, voxel blocks, pixelated textures, cubic world",
    "3d_cartoon": "stylized 3D animated film look, expressive characters, smooth shading",
    "photorealistic": "photorealistic, cinematic lighting, high detail, natural motion",
}

_CLIENT_ID = uuid.uuid4().hex
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JOBS: dict[str, dict] = {}
_CANCELLED: set[str] = set()
_LOCK = threading.Lock()
_INFO_CACHE: dict = {"t": 0.0, "data": None}


class VideoError(Exception):
    """Actionable error. `code` is machine-readable, `action` tells the user what to do."""

    def __init__(self, code, message, action="", scene_index=None):
        super().__init__(message)
        self.code, self.message, self.action, self.scene_index = code, message, action, scene_index

    def to_dict(self):
        return {"code": self.code, "message": self.message, "action": self.action,
                "scene_index": self.scene_index}


class _HttpStatus(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


# ----------------------------------------------------------------- helpers
def _base():
    return os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")


def _root():
    return Path(os.environ.get("VIDEO_OUTPUT_DIR", "storage/jobs")).resolve()


def _safe_id(job_id):
    if not isinstance(job_id, str) or not _SAFE_ID.match(job_id):
        raise VideoError("invalid_job_id", "job_id must match [A-Za-z0-9_-]{1,64}.")
    return job_id


def _http(method, path, data=None, headers=None, timeout=30):
    req = request.Request(_base() + path, data=data, method=method, headers=headers or {})
    try:
        with request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except error.HTTPError as e:
        raise _HttpStatus(e.code, e.read().decode("utf-8", "replace")) from None
    except (error.URLError, OSError) as e:
        raise VideoError("comfyui_unreachable",
                         f"Cannot reach ComfyUI at {_base()}: {getattr(e, 'reason', e)}",
                         "Start ComfyUI and set COMFYUI_URL to its address.") from None


def _json(method, path, payload=None, timeout=30):
    data, headers = None, {}
    if payload is not None:
        data, headers = json.dumps(payload).encode(), {"Content-Type": "application/json"}
    try:
        raw = _http(method, path, data, headers, timeout)
    except _HttpStatus as e:
        raise VideoError("comfyui_http_error", f"ComfyUI HTTP {e.code} on {path}: {e.text[:300]}") from None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        raise VideoError("comfyui_bad_response", f"ComfyUI returned non-JSON for {path}.") from None


def _job(job_id, **kw):
    with _LOCK:
        j = _JOBS.setdefault(job_id, {})
        j.update(kw)
        j["updated_at"] = time.time()


def _scene_state(job_id, idx, **kw):
    with _LOCK:
        _JOBS[job_id]["scenes"][idx].update(kw)
        _JOBS[job_id]["updated_at"] = time.time()


def get_job_status(job_id):
    """Snapshot of a job (status, per-scene state, clips, warnings, error) or None."""
    with _LOCK:
        j = _JOBS.get(job_id)
        return copy.deepcopy(j) if j else None


def cancel_job(job_id):
    """Request cancellation; the active ComfyUI prompt is interrupted."""
    _CANCELLED.add(job_id)
    return get_job_status(job_id) is not None


# ----------------------------------------------------------------- config
def _load_config():
    path = os.environ.get("COMFYUI_WORKFLOW_CONFIG")
    if not path:
        raise VideoError(
            "workflow_not_configured", "COMFYUI_WORKFLOW_CONFIG is not set; no video workflow is configured.",
            "In ComfyUI export your model's workflow via 'Save (API Format)', write a JSON config mapping its "
            "inputs (schema: docstring of backend/video.py) and set COMFYUI_WORKFLOW_CONFIG to that file.")
    p = Path(path)
    try:
        cfg = json.loads(p.read_text("utf-8"))
    except (OSError, ValueError) as e:
        raise VideoError("workflow_config_invalid", f"Cannot read workflow config {p}: {e}",
                         "Fix the path or JSON syntax.") from None
    if not isinstance(cfg.get("models"), dict) or not cfg["models"]:
        raise VideoError("workflow_config_invalid", "Config has no 'models' entries.",
                         "Add at least one model entry (see the docstring of backend/video.py).")
    cfg["_dir"] = str(p.parent)
    return cfg


def _select_model(cfg, requested):
    models = cfg["models"]
    name = requested or cfg.get("default_model") or (next(iter(models)) if len(models) == 1 else None)
    if not name:
        raise VideoError("model_not_selected", "No model selected.",
                         f"Set settings['model'] to one of {sorted(models)} or set 'default_model'.")
    if name not in models:
        raise VideoError("model_not_configured", f"Model '{name}' is not in the workflow config.",
                         f"Configured models: {sorted(models)}.")
    return name, models[name]


def _load_variant(cfg, name, m, kind, required):
    v = m.get(kind)
    if not v:
        if required:
            raise VideoError("workflow_config_invalid", f"Model '{name}' has no '{kind}' workflow.",
                             f"Add a '{kind}' entry with 'file' and 'bindings'.")
        return None
    f = Path(v.get("file", ""))
    f = f if f.is_absolute() else Path(cfg["_dir"]) / f
    try:
        wf = json.loads(f.read_text("utf-8"))
    except (OSError, ValueError) as e:
        raise VideoError("workflow_file_invalid", f"Cannot read workflow file {f}: {e}",
                         "Re-export the workflow in API format.") from None
    if not isinstance(wf, dict) or "nodes" in wf or not all(
            isinstance(n, dict) and "class_type" in n for n in wf.values()):
        raise VideoError("workflow_file_invalid", f"{f.name} is not ComfyUI API format.",
                         "Use 'Save (API Format)' in ComfyUI (enable Dev mode options).")
    b = v.get("bindings") or {}
    need = REQUIRED_BINDINGS + (("reference_image",) if kind == "reference" else ())
    missing = [k for k in need if k not in b]
    if missing:
        raise VideoError("workflow_config_invalid", f"'{kind}' bindings for '{name}' lack: {missing}.",
                         "Map each to [node_id, input_name] from your exported workflow.")
    for k, ref in b.items():
        ok = isinstance(ref, (list, tuple)) and len(ref) == 2 and str(ref[0]) in wf \
            and ref[1] in wf[str(ref[0])].get("inputs", {})
        if not ok:
            raise VideoError("workflow_config_invalid",
                             f"Binding '{k}' -> {ref} does not match a node input in {f.name}.",
                             "Check the node ID and input name in the exported API JSON.")
    return {"workflow": wf, "bindings": {k: (str(r[0]), r[1]) for k, r in b.items()}}


def _object_info():
    if _INFO_CACHE["data"] is None or time.time() - _INFO_CACHE["t"] > 30:
        _INFO_CACHE.update(t=time.time(), data=_json("GET", "/object_info", timeout=60))
    return _INFO_CACHE["data"]


def _verify_variant(variant):
    """Return problems: uninstalled node classes or model/checkpoint names not offered by ComfyUI."""
    info, problems = _object_info(), []
    bound = set(variant["bindings"].values())
    for nid, node in variant["workflow"].items():
        ct = node["class_type"]
        if ct not in info:
            problems.append(f"node {nid}: class '{ct}' is not installed (missing custom node?)")
            continue
        spec = {**(info[ct].get("input", {}).get("required") or {}),
                **(info[ct].get("input", {}).get("optional") or {})}
        for inp, val in node.get("inputs", {}).items():
            if isinstance(val, list) or (nid, inp) in bound or inp not in spec or not isinstance(val, str):
                continue
            s = spec[inp]
            opts = s[0] if s and isinstance(s[0], list) else (
                s[1].get("options") if len(s) > 1 and s[0] == "COMBO" and isinstance(s[1], dict) else None)
            if opts is not None and val not in opts:
                problems.append(f"node {nid} ({ct}).{inp}: '{val}' is not installed "
                                f"(available: {', '.join(map(str, opts[:5]))}{'...' if len(opts) > 5 else ''})")
    return problems


def check_environment():
    """Report ComfyUI reachability and which configured models are verified installed."""
    rep = {"comfyui_url": _base(), "reachable": False, "models": {}, "errors": []}
    try:
        _json("GET", "/system_stats", timeout=10)
        rep["reachable"] = True
    except VideoError as e:
        rep["errors"].append(e.to_dict())
    try:
        cfg = _load_config()
    except VideoError as e:
        rep["errors"].append(e.to_dict())
        return rep
    for name, m in cfg["models"].items():
        try:
            probs = []
            for kind in ("text", "reference"):
                v = _load_variant(cfg, name, m, kind, kind == "text")
                if v and rep["reachable"]:
                    probs += [f"[{kind}] {p}" for p in _verify_variant(v)]
            rep["models"][name] = {"available": rep["reachable"] and not probs, "problems": probs}
        except VideoError as e:
            rep["models"][name] = {"available": False, "problems": [e.message]}
    return rep


def list_available_models():
    return [n for n, r in check_environment()["models"].items() if r["available"]]


# ----------------------------------------------------------------- planning
def _parse_ratio(v):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[:xX/]\s*(\d+(?:\.\d+)?)\s*", str(v))
    if not m or float(m[1]) <= 0 or float(m[2]) <= 0:
        raise VideoError("invalid_settings", f"Invalid aspect ratio '{v}'.", "Use e.g. 16:9, 9:16, 1:1 or custom.")
    return float(m[1]), float(m[2])


def resolve_dimensions(settings, multiple=1):
    """(width, height) from explicit size, or aspect_ratio + resolution (short side)."""
    mult = max(1, int(multiple))
    rnd = lambda v: max(mult, int(round(v / mult)) * mult)
    ar = str(settings.get("aspect_ratio", "16:9")).lower()
    if settings.get("width") and settings.get("height"):
        return rnd(float(settings["width"])), rnd(float(settings["height"]))
    if ar == "custom":
        if settings.get("custom_width") and settings.get("custom_height"):
            return rnd(float(settings["custom_width"])), rnd(float(settings["custom_height"]))
        if not settings.get("custom_aspect_ratio"):
            raise VideoError("invalid_settings", "Custom aspect ratio needs custom_width+custom_height "
                             "or custom_aspect_ratio.")
        ar = settings["custom_aspect_ratio"]
    a, b = _parse_ratio(ar)
    res = float(settings.get("resolution", 480))
    return (rnd(res * a / b), rnd(res)) if a >= b else (rnd(res), rnd(res * b / a))


def _frames_for(duration, fps, m, idx):
    mult, off = int(m.get("frame_multiple", 1)), int(m.get("frame_offset", 0))
    target = max(1, round(duration * fps))
    frames = max(0, round((target - off) / mult)) * mult + off
    mx, mn = m.get("max_frames"), m.get("min_frames")
    if mx and target > mx + mult:
        raise VideoError("scene_too_long",
                         f"Scene {idx + 1} needs {duration:.1f}s but this model supports at most {mx / fps:.1f}s per clip.",
                         "Split the scene into shorter scenes in the storyboard.", idx)
    while mx and frames > mx:
        frames -= mult
    while mn and frames < mn:
        frames += mult
    return frames


def _style_suffix(style):
    if not style:
        return ""
    key = re.sub(r"[\s\-]+", "_", str(style).strip().lower())
    return STYLE_PRESETS.get(key, f"{str(style).strip()[:100]} style")


def _plan(sb, m, has_ref_variant):
    if not isinstance(sb, dict) or not isinstance(sb.get("scenes"), list) or not sb["scenes"]:
        raise VideoError("invalid_storyboard", "Storyboard must contain a non-empty 'scenes' list.")
    st = sb.get("settings") or {}
    chars = sb.get("characters") or {}
    warnings = []
    fps = int(st.get("fps") or m.get("fps") or 24)
    w, h = resolve_dimensions(st, m.get("dimension_multiple", 1))
    if m.get("max_pixels") and w * h > m["max_pixels"]:
        raise VideoError("resolution_too_high", f"{w}x{h} exceeds this model's limit of {m['max_pixels']} pixels.",
                         "Lower settings['resolution'].")
    scenes = sb["scenes"]
    given = [s.get("duration") for s in scenes]
    known = sum(float(d) for d in given if d)
    missing = [i for i, d in enumerate(given) if not d]
    if missing:
        total = st.get("duration")
        if not total or float(total) <= known:
            raise VideoError("invalid_storyboard", "Some scenes lack 'duration' and settings['duration'] "
                             "cannot fill them.", "Give every scene a duration in seconds.")
        given = [float(d) if d else (float(total) - known) / len(missing) for d in given]
    durs = [float(d) for d in given]
    total = sum(durs)
    if not (MIN_TOTAL_SECONDS - 0.05 <= total <= MAX_TOTAL_SECONDS + 0.05):
        raise VideoError("invalid_duration", f"Total duration {total:.1f}s is outside "
                         f"{MIN_TOTAL_SECONDS:.0f}-{MAX_TOTAL_SECONDS:.0f}s.", "Adjust scene durations.")
    base_seed = int(st["seed"]) if st.get("seed") is not None else random.randint(0, 2**32 - 1)
    out = []
    for i, s in enumerate(scenes):
        text = (s.get("prompt") or s.get("description") or "").strip()
        if not text:
            raise VideoError("invalid_storyboard", f"Scene {i + 1} has no prompt.", scene_index=i)
        parts, ref = [text], s.get("reference_image")
        for cname in s.get("characters") or []:
            c = chars.get(cname)
            if c is None:
                raise VideoError("invalid_storyboard", f"Scene {i + 1} uses unknown character '{cname}'.",
                                 "Define it under storyboard['characters'].", i)
            c = {"reference_image": c} if isinstance(c, str) else c
            if c.get("description"):
                parts.append(f"{cname}: {c['description']}")
            ref = ref or c.get("reference_image")
        style = _style_suffix(s.get("style") or st.get("style"))
        if style:
            parts.append(style)
        use_ref = None
        if ref:
            rp = Path(str(ref))
            if not rp.is_file() or rp.suffix.lower() not in IMAGE_EXT:
                raise VideoError("reference_invalid", f"Reference image for scene {i + 1} is missing or not "
                                 f"an image: {rp}", "Provide an existing png/jpg/webp file.", i)
            if has_ref_variant:
                use_ref = rp
            else:
                warnings.append(f"Scene {i + 1}: model has no 'reference' workflow configured; "
                                "using text description only for character consistency.")
        out.append({"index": i, "prompt": ", ".join(parts), "duration": durs[i],
                    "frames": _frames_for(durs[i], fps, m, i), "reference": use_ref,
                    "negative": s.get("negative_prompt") or st.get("negative_prompt") or m.get("default_negative_prompt"),
                    "seed": int(s["seed"]) if s.get("seed") is not None else base_seed})
    return {"w": w, "h": h, "fps": fps, "scenes": out, "warnings": warnings}


# ----------------------------------------------------------------- ComfyUI I/O
def _upload_image(path, job_id):
    data = path.read_bytes()
    if len(data) > 20 * 1024 * 1024:
        raise VideoError("reference_invalid", f"Reference image too large (>20 MB): {path.name}")
    name = f"{job_id}_{uuid.uuid4().hex[:8]}{path.suffix.lower()}"
    b = uuid.uuid4().hex
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    body = (f'--{b}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode() + data + (
        f'\r\n--{b}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{b}--\r\n').encode()
    try:
        raw = _http("POST", "/upload/image", body, {"Content-Type": f"multipart/form-data; boundary={b}"}, 120)
    except _HttpStatus as e:
        raise VideoError("upload_failed", f"ComfyUI rejected the reference image: {e.text[:200]}") from None
    r = json.loads(raw)
    return f"{r['subfolder']}/{r['name']}" if r.get("subfolder") else r["name"]


def _node_errors(text):
    try:
        d = json.loads(text)
    except ValueError:
        return text[:300]
    msgs = [d.get("error", {}).get("message", "")] if isinstance(d.get("error"), dict) else []
    for nid, ne in (d.get("node_errors") or {}).items():
        for er in ne.get("errors", []):
            msgs.append(f"node {nid} ({ne.get('class_type')}): {er.get('message')} {er.get('details', '')}".strip())
    return "; ".join(x for x in msgs if x) or text[:300]


def _submit(workflow):
    try:
        raw = _http("POST", "/prompt", json.dumps({"prompt": workflow, "client_id": _CLIENT_ID}).encode(),
                    {"Content-Type": "application/json"})
    except _HttpStatus as e:
        raise VideoError("workflow_rejected", f"ComfyUI rejected the workflow: {_node_errors(e.text)}",
                         "Fix the reported nodes/models in ComfyUI, re-export in API format, update the config.") from None
    pid = json.loads(raw).get("prompt_id")
    if not pid:
        raise VideoError("workflow_rejected", "ComfyUI did not return a prompt_id.")
    return pid


def _in_queue(pid):
    q = _json("GET", "/queue")
    return any(len(e) > 1 and e[1] == pid for k in ("queue_running", "queue_pending") for e in q.get(k, []))


def _wait(job_id, pid, timeout):
    deadline, gone = time.time() + timeout, 0
    while time.time() < deadline:
        if job_id in _CANCELLED:
            for call in (lambda: _json("POST", "/queue", {"delete": [pid]}), lambda: _json("POST", "/interrupt", {})):
                try:
                    call()
                except VideoError:
                    pass
            raise VideoError("cancelled", "Generation was cancelled.")
        entry = _json("GET", f"/history/{pid}").get(pid)
        if entry:
            stt = entry.get("status", {})
            if stt.get("status_str") == "error":
                for name, data in stt.get("messages", []):
                    if name == "execution_error":
                        raise VideoError("generation_failed", f"ComfyUI execution error in node "
                                         f"{data.get('node_id')} ({data.get('node_type')}): "
                                         f"{str(data.get('exception_message', '')).strip()[:300]}")
                raise VideoError("generation_failed", "ComfyUI reported a failed execution.")
            if entry.get("outputs") or stt.get("completed"):
                return entry
        elif not _in_queue(pid):
            gone += 1
            if gone >= 3:
                raise VideoError("generation_failed", "The job vanished from the ComfyUI queue "
                                 "(ComfyUI may have restarted).")
        else:
            gone = 0
        time.sleep(POLL_SECONDS)
    raise VideoError("generation_timeout", f"Generation exceeded {timeout}s.",
                     "Use shorter scenes/lower resolution or raise 'timeout_seconds' in the config.")


def _find_files(entry, output_node):
    found = []
    for nid, out in (entry.get("outputs") or {}).items():
        if output_node and str(nid) != str(output_node):
            continue
        for items in out.values():
            for it in items if isinstance(items, list) else []:
                if isinstance(it, dict) and Path(it.get("filename", "")).suffix.lower() in VIDEO_EXT:
                    found.append(it)
    final = [f for f in found if f.get("type") == "output"]
    return final or found


def _download(item, dest):
    q = parse.urlencode({"filename": item["filename"], "subfolder": item.get("subfolder", ""),
                         "type": item.get("type", "output")})
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with request.urlopen(_base() + "/view?" + q, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        os.replace(tmp, dest)
    except (error.URLError, OSError) as e:
        tmp.unlink(missing_ok=True)
        raise VideoError("download_failed", f"Could not download '{item['filename']}': {e}") from None


# ----------------------------------------------------------------- validation
def _probe(path):
    cmd = [os.environ.get("FFPROBE_BIN", "ffprobe"), "-v", "error", "-count_frames", "-select_streams", "v:0",
           "-show_entries", "stream=codec_name,width,height,avg_frame_rate,nb_read_frames:format=duration",
           "-of", "json", str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        raise VideoError("ffprobe_missing", "ffprobe is not installed.", "Install FFmpeg and add it to PATH.") from None
    except subprocess.TimeoutExpired:
        raise VideoError("clip_invalid", f"ffprobe timed out on {Path(path).name}.") from None
    try:
        d = json.loads(p.stdout or "{}")
        s = d["streams"][0]
        num, den = s["avg_frame_rate"].split("/")
        fps = float(num) / float(den) if float(den) else 0.0
        frames = int(s.get("nb_read_frames") or 0)
        dur = float(d.get("format", {}).get("duration") or (frames / fps if fps else 0))
        return {"width": int(s["width"]), "height": int(s["height"]), "fps": round(fps, 3), "frames": frames,
                "duration": round(dur, 3), "codec": s.get("codec_name"), "warnings": p.stderr.strip()[:200]}
    except (KeyError, IndexError, ValueError, ZeroDivisionError):
        raise VideoError("clip_invalid", f"{Path(path).name} has no readable video stream.") from None


def _validate_clip(path, scene, ctx):
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 1024:
        raise VideoError("clip_invalid", f"Clip file missing or empty: {p.name}")
    meta = _probe(p)
    if meta["frames"] < 1 or meta["duration"] <= 0:
        raise VideoError("clip_invalid", f"{p.name} contains no decodable frames.")
    if meta["frames"] < 0.9 * scene["frames"]:
        raise VideoError("clip_invalid", f"{p.name} has {meta['frames']} frames; expected about {scene['frames']}.")
    if (meta["width"], meta["height"]) != (ctx["w"], ctx["h"]):
        meta["note"] = f"model returned {meta['width']}x{meta['height']}; render will rescale"
    return meta


# ----------------------------------------------------------------- manual import
def import_clips(job_id, paths, storyboard=None):
    """Import manually generated .mp4 scene clips into a job; no ComfyUI needed.

    `paths` is the ordered list (scene 1 first). Every file is validated (exists, .mp4, decodable video)
    BEFORE anything is written. Clips are copied to <VIDEO_OUTPUT_DIR>/<job_id>/clips/scene_NNN.mp4 and
    the new paths are returned in scene order, ready for render_video(). Any earlier scene_* files in
    that job's clips folder are replaced. If `storyboard` is given, the clip count must match its scenes
    and large duration differences are reported in get_job_status(job_id)["warnings"].
    Raises VideoError (code "import_invalid" / "import_failed" / ffprobe errors); never fakes success.
    """
    job_id = _safe_id(job_id)
    if not isinstance(paths, (list, tuple)) or not paths:
        raise VideoError("import_invalid", "Provide a non-empty ordered list of .mp4 paths.")
    scenes = storyboard.get("scenes") if isinstance(storyboard, dict) else None
    if scenes is not None and len(scenes) != len(paths):
        raise VideoError("import_invalid", f"Got {len(paths)} clips but the storyboard has {len(scenes)} scenes.",
                         "Provide exactly one .mp4 per scene, in scene order.")
    sources, metas, warnings = [], [], []
    for i, raw in enumerate(paths):
        p = Path(str(raw)).resolve()
        if p.suffix.lower() != ".mp4":
            raise VideoError("import_invalid", f"Scene {i + 1}: '{p.name}' is not an .mp4 file.",
                             "Export the clip as MP4.", i)
        if not p.is_file() or p.stat().st_size < 1024:
            raise VideoError("import_invalid", f"Scene {i + 1}: file is missing or empty: {p}",
                             "Check the path.", i)
        try:
            meta = _probe(p)
        except VideoError as e:
            e.scene_index = i
            raise
        if meta["frames"] < 1 or meta["duration"] <= 0:
            raise VideoError("import_invalid", f"Scene {i + 1}: {p.name} has no decodable frames.",
                             "Re-export the clip.", i)
        want = (scenes[i].get("duration") if scenes and isinstance(scenes[i], dict) else None)
        if want and abs(meta["duration"] / float(want) - 1) > 0.15:
            warnings.append(f"Scene {i + 1}: clip is {meta['duration']:.1f}s but the storyboard asks for "
                            f"{float(want):.1f}s; render will stretch/trim to fit.")
        sources.append(p)
        metas.append(meta)
    clips_dir = _root() / job_id / "clips"
    stage = clips_dir / f".import_{uuid.uuid4().hex[:8]}"
    try:
        clips_dir.mkdir(parents=True, exist_ok=True)
        stage.mkdir()
        for i, src in enumerate(sources):  # stage first: a source may already live in clips_dir
            shutil.copyfile(src, stage / f"scene_{i + 1:03d}.mp4")
        for old in clips_dir.glob("scene_*"):
            if old.is_file():
                old.unlink()
        out = []
        for f in sorted(stage.iterdir()):
            os.replace(f, clips_dir / f.name)
            out.append(str(clips_dir / f.name))
    except OSError as e:
        raise VideoError("import_failed", f"Could not copy clips into the job folder: {e}") from None
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    _job(job_id, status="completed", source="import", signature=None, done={}, clips=list(out),
         clip_meta=metas, total_scenes=len(out), completed_scenes=len(out), warnings=warnings, error=None,
         scenes=[{"index": i, "status": "done", "attempts": 0, "prompt_id": None, "error": None}
                 for i in range(len(out))])
    return out


# ----------------------------------------------------------------- generation
def _generate_scene(job_id, scene, ctx, variant, seed, dest_dir):
    idx, m = scene["index"], ctx["m"]
    values = {"prompt": scene["prompt"], "width": ctx["w"], "height": ctx["h"], "frames": scene["frames"],
              "fps": ctx["fps"], "seed": seed, "filename_prefix": f"{job_id}_s{idx:03d}"}
    if scene["negative"]:
        values["negative_prompt"] = scene["negative"]
    if scene["reference"] is not None:
        values["reference_image"] = _upload_image(scene["reference"], job_id)
    wf = copy.deepcopy(variant["workflow"])
    for key, val in values.items():
        if key in variant["bindings"]:
            nid, inp = variant["bindings"][key]
            wf[nid]["inputs"][inp] = val
    pid = _submit(wf)
    _scene_state(job_id, idx, prompt_id=pid, status="running")
    entry = _wait(job_id, pid, int(m.get("timeout_seconds", 1800)))
    files = _find_files(entry, m.get("output_node"))
    if not files:
        raise VideoError("no_video_output", "The workflow finished but produced no video file "
                         "(animated images/frame sequences are unsupported).",
                         "End the workflow with a video save node (e.g. a SaveVideo-type node set to mp4/webm) "
                         "or set 'output_node' in the config.")
    dest = dest_dir / f"scene_{idx + 1:03d}{Path(files[0]['filename']).suffix.lower()}"
    _download(files[0], dest)
    try:
        return dest, _validate_clip(dest, scene, ctx)
    except VideoError:
        dest.unlink(missing_ok=True)
        raise


def generate_video(storyboard, job_id):
    """Generate every scene in order via ComfyUI. Returns ordered list of validated clip paths.

    Blocking: run in a worker thread/executor. Raises VideoError (see .to_dict()) on any failure;
    never returns placeholder files. Re-calling with the same job_id and identical storyboard reuses
    already-valid clips, so only failed scenes are regenerated.
    """
    job_id = _safe_id(job_id)
    started = time.time()
    _CANCELLED.discard(job_id)
    try:
        cfg = _load_config()
        st = (storyboard or {}).get("settings") or {}
        name, m = _select_model(cfg, st.get("model"))
        variants = {"text": _load_variant(cfg, name, m, "text", True),
                    "reference": _load_variant(cfg, name, m, "reference", False)}
        plan = _plan(storyboard, m, variants["reference"] is not None)
        _json("GET", "/system_stats", timeout=10)
        for kind, v in variants.items():
            if v is None or (kind == "reference" and not any(s["reference"] for s in plan["scenes"])):
                continue
            problems = _verify_variant(v)
            if problems:
                raise VideoError("model_not_installed",
                                 f"Model '{name}' ({kind} workflow) is not fully installed in ComfyUI: "
                                 + "; ".join(problems[:5]),
                                 "Install the missing models/custom nodes in ComfyUI or fix the workflow.")
        sig = hashlib.sha256(json.dumps(storyboard, sort_keys=True, default=str).encode()).hexdigest()
        prior = get_job_status(job_id)
        reuse = prior.get("done", {}) if prior and prior.get("signature") == sig else {}
        n = len(plan["scenes"])
        _job(job_id, status="running", model=name, signature=sig, total_scenes=n, completed_scenes=0,
             clips=[], done=dict(reuse), clip_meta=[], warnings=list(plan["warnings"]), error=None,
             started_at=started, width=plan["w"], height=plan["h"], fps=plan["fps"],
             scenes=[{"index": s["index"], "status": "pending", "attempts": 0, "prompt_id": None,
                      "error": None} for s in plan["scenes"]])
        ctx = {"m": m, "w": plan["w"], "h": plan["h"], "fps": plan["fps"]}
        clips_dir = _root() / job_id / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        retries = int(m.get("max_retries", 2))
        clips, metas = [], []
        for sc in plan["scenes"]:
            i = sc["index"]
            _job(job_id, current_scene=i)
            cached = reuse.get(i)
            if cached and Path(cached["path"]).is_file():
                try:
                    metas.append(_validate_clip(cached["path"], sc, ctx))
                    clips.append(cached["path"])
                    _scene_state(job_id, i, status="done")
                    _job(job_id, completed_scenes=len(clips))
                    continue
                except VideoError:
                    pass
            variant = variants["reference"] if sc["reference"] is not None else variants["text"]
            for attempt in range(1, retries + 2):
                seed = sc["seed"] if attempt == 1 else random.randint(0, 2**32 - 1)
                _scene_state(job_id, i, status="running", attempts=attempt)
                try:
                    path, meta = _generate_scene(job_id, sc, ctx, variant, seed, clips_dir)
                    break
                except VideoError as e:
                    e.scene_index = i
                    _scene_state(job_id, i, error=e.message)
                    if e.code not in RETRYABLE or attempt > retries:
                        _scene_state(job_id, i, status="failed")
                        raise
                    log.warning("job %s scene %d attempt %d failed (%s); retrying", job_id, i + 1, attempt, e.code)
            clips.append(str(path))
            metas.append(meta)
            with _LOCK:
                _JOBS[job_id]["done"][i] = {"path": str(path)}
            _scene_state(job_id, i, status="done", error=None)
            _job(job_id, completed_scenes=len(clips), clips=list(clips), clip_meta=list(metas))
        _job(job_id, status="completed", clips=list(clips), clip_meta=metas, current_scene=None,
             finished_at=time.time())
        return clips
    except VideoError as e:
        _job(job_id, status="cancelled" if e.code == "cancelled" else "failed", error=e.to_dict())
        raise
    except Exception as e:  # unexpected: surface, never fake success
        err = VideoError("internal_error", f"Unexpected error: {type(e).__name__}: {e}")
        _job(job_id, status="failed", error=err.to_dict())
        raise err from e
    finally:
        _CANCELLED.discard(job_id)