"""FastAPI backend for the text-to-video app.

Run:  uvicorn backend.main:app --host 127.0.0.1 --port 8000   (from the project root)

Pipeline per job: planner.create_storyboard -> video.generate_video -> render.render_video

Integration contracts with Claude 3 (video.py / render.py):
  generate_video(storyboard: dict, job_id: str[, progress_callback]) -> list of clips (one per scene, in order).
      Each clip is a path string or a dict containing "path" (or "video_path"/"file").
      May be sync or async. Optional kwarg `progress_callback(current_scene: int, fraction: float = 0.0)`
      (1-based scene, fraction 0..1 within the scene) is passed only if the function declares it.
      Must raise on failure (the real error is reported in the job).
  render_video(job_id: str, clips: list, settings: dict, audio_path: str | None = None)
      -> path to the final .mp4 (str/Path) or a dict containing "path" (or "video_path"/"output_path"/"file").
      May be sync or async. Must raise on failure.
      settings keys: aspect_ratio, resolution, duration, art_style, voice_mode, voice_settings,
                     scene_durations, narration (list of {scene,start,duration,text} when voice_mode == "ai"),
                     output_dir.

Manual clip import: POST /api/jobs/{id}/import-clips (multipart "files", MP4s in scene order) saves uploads
to a temporary directory, calls video.import_clips(job_id, paths, storyboard=None), stores the returned clips
on the job, and always deletes the temporary files. import_clips must copy/move files out of the temp dir
(returned paths inside it are rejected). It may be sync or async and must raise on invalid input.

Env: DATA_DIR (default ./data), MAX_AUDIO_MB (50), MAX_CLIP_MB (500), MAX_CONCURRENT_JOBS (1), CORS_ORIGINS,
     plus the planner's GEMINI_* variables. API keys are never returned to clients.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, File, HTTPException, Path as PathParam, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

try:
    from . import planner
except ImportError:  # running as `uvicorn main:app` from inside backend/
    import planner

log = logging.getLogger("t2v.backend")

# --------------------------------------------------------------------------- config
DATA_DIR = Path(os.getenv("DATA_DIR", "data")).resolve()
DB_PATH = DATA_DIR / "jobs.sqlite3"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
TMP_DIR = DATA_DIR / "tmp"
MAX_CLIP_BYTES = int(float(os.getenv("MAX_CLIP_MB", "500")) * 1024 * 1024)
MAX_AUDIO_BYTES = int(float(os.getenv("MAX_AUDIO_MB", "50")) * 1024 * 1024)
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
CORS_ORIGINS = [o.strip() for o in os.getenv(
    "CORS_ORIGINS", "http://localhost:3000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:5500,http://127.0.0.1:5500").split(",") if o.strip()]
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}
JOB_ID_PATTERN = r"^[0-9a-f]{32}$"
AUDIO_UPLOAD_STATES = {"queued", "planning", "generating", "completed"}
ACTIVE_STATES = {"queued", "planning", "generating", "rendering"}

_sem: Optional[asyncio.Semaphore] = None
_tasks: set[asyncio.Task] = set()


def _safe(msg: Any) -> str:
    text = str(msg)
    key = os.getenv("GEMINI_API_KEY")
    if key:
        text = text.replace(key, "[redacted]")
    return text[:1500]


# --------------------------------------------------------------------------- job store (SQLite)
_db_lock = threading.RLock()
_JSON_COLS = {"request", "storyboard", "clips", "errors", "warnings", "result"}
_SCHEMA = """CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, status TEXT NOT NULL, current_scene INTEGER, total_scenes INTEGER,
    progress INTEGER NOT NULL DEFAULT 0, request TEXT, storyboard TEXT, clips TEXT,
    errors TEXT, warnings TEXT, audio_path TEXT, video_path TEXT, result TEXT,
    created_at REAL, updated_at REAL)"""


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH, timeout=30)


def db_init() -> None:
    for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR, TMP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(TMP_DIR, ignore_errors=True)  # leftovers from an interrupted import
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    with _db_lock, closing(_connect()) as c:
        c.execute(_SCHEMA)
        now = time.time()
        # jobs interrupted by a restart cannot resume
        c.execute("UPDATE jobs SET status='completed', updated_at=? WHERE status='rendering' AND video_path IS NOT NULL", (now,))
        err = json.dumps([{"stage": "server", "message": "Server restarted while the job was running.", "time": now}])
        c.execute("UPDATE jobs SET status='failed', errors=?, updated_at=? WHERE status NOT IN ('completed','failed')", (err, now))
        c.commit()


def db_create(job_id: str, request: dict) -> None:
    now = time.time()
    with _db_lock, closing(_connect()) as c:
        c.execute("INSERT INTO jobs(id,status,progress,request,errors,warnings,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                  (job_id, "queued", 0, json.dumps(request), "[]", "[]", now, now))
        c.commit()


def db_get(job_id: str) -> Optional[dict]:
    with _db_lock, closing(_connect()) as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    for k in _JSON_COLS:
        d[k] = json.loads(d[k]) if d.get(k) else None
    d["errors"], d["warnings"] = d["errors"] or [], d["warnings"] or []
    return d


def db_update(job_id: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    cols, vals = [], []
    for k, v in fields.items():
        cols.append(f"{k}=?")
        vals.append(json.dumps(v, default=str) if k in _JSON_COLS else v)
    with _db_lock, closing(_connect()) as c:
        c.execute(f"UPDATE jobs SET {', '.join(cols)} WHERE id=?", (*vals, job_id))
        c.commit()


def add_issue(job_id: str, kind: Literal["errors", "warnings"], stage: str, message: Any) -> None:
    with _db_lock:
        job = db_get(job_id)
        if not job:
            return
        items = job[kind]
        items.append({"stage": stage, "message": _safe(message), "time": time.time()})
        db_update(job_id, **{kind: items})


def begin_render(job_id: str) -> Optional[str]:
    """Atomically move generating -> rendering and return the audio path to use (latest upload)."""
    with _db_lock:
        job = db_get(job_id)
        db_update(job_id, status="rendering", progress=85, current_scene=None)
        return job["audio_path"] if job else None


def attach_audio(job_id: str, path: Path) -> tuple[str, Optional[str]]:
    """Atomically attach an uploaded audio file. Returns (previous_status, previous_audio_path)."""
    with _db_lock:
        job = db_get(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] not in AUDIO_UPLOAD_STATES:
            raise HTTPException(409, f"Audio cannot be attached while job is '{job['status']}'")
        fields: dict[str, Any] = {"audio_path": str(path)}
        if job["status"] == "completed":  # claim the job for a re-render with the new audio
            fields.update(status="rendering", progress=85, current_scene=None)
        db_update(job_id, **fields)
        return job["status"], job["audio_path"]


def store_clips(job_id: str, clips: list) -> str:
    """Atomically attach imported clips to a job that is not running. Returns the job status."""
    with _db_lock:
        job = db_get(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] in ACTIVE_STATES:
            raise HTTPException(409, f"Clips cannot be imported while job is '{job['status']}'")
        db_update(job_id, clips=clips)
        return job["status"]


# --------------------------------------------------------------------------- request models
class VoiceSettings(BaseModel):
    voice: Optional[str] = Field(None, max_length=64, pattern=r"^[\w .\-]+$")
    language: str = Field("en", max_length=16, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")
    speed: float = Field(1.0, ge=0.5, le=2.0)
    pitch: float = Field(0.0, ge=-12, le=12)


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=3, max_length=2000)
    duration: int = Field(..., ge=planner.MIN_DURATION, le=planner.MAX_DURATION)
    aspect_ratio: str = "16:9"
    resolution: str = "720p"
    art_style: str = "cinematic"
    voice_mode: Literal["none", "ai", "upload"] = "none"
    voice_settings: Optional[VoiceSettings] = None

    @field_validator("prompt")
    @classmethod
    def _prompt(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("prompt is too short")
        return v

    @field_validator("aspect_ratio")
    @classmethod
    def _ar(cls, v: str) -> str:
        if v not in planner.ASPECT_RATIOS:
            raise ValueError(f"must be one of {', '.join(planner.ASPECT_RATIOS)}")
        return v

    @field_validator("resolution")
    @classmethod
    def _res(cls, v: str) -> str:
        if v not in planner.RESOLUTIONS:
            raise ValueError(f"must be one of {', '.join(planner.RESOLUTIONS)}")
        return v

    @field_validator("art_style")
    @classmethod
    def _style(cls, v: str) -> str:
        try:
            return planner.normalize_style(v)
        except planner.PlannerError as e:
            raise ValueError(str(e)) from None


# --------------------------------------------------------------------------- pipeline
def _load(name: str):
    try:
        return importlib.import_module(f"{__package__}.{name}" if __package__ else name)
    except ImportError as e:
        raise RuntimeError(f"Cannot import required module '{name}': {e}") from None


def _load_or_500(name: str):
    try:
        return _load(name)
    except RuntimeError as e:
        raise HTTPException(500, str(e)) from None


async def _call(fn, *args, **kwargs):
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    res = await asyncio.to_thread(fn, *args, **kwargs)
    return await res if inspect.isawaitable(res) else res


def _clip_path(clip: Any) -> Optional[str]:
    if isinstance(clip, (str, Path)):
        return str(clip)
    if isinstance(clip, dict):
        for k in ("path", "video_path", "file"):
            if isinstance(clip.get(k), (str, Path)):
                return str(clip[k])
    return None


def _check_clips(clips: Any, scenes: int) -> None:
    if not isinstance(clips, (list, tuple)) or not clips:
        raise RuntimeError("generate_video returned no clips")
    if len(clips) != scenes:
        raise RuntimeError(f"generate_video returned {len(clips)} clips for {scenes} scenes")
    for i, clip in enumerate(clips, 1):
        p = _clip_path(clip)
        if p is None:
            raise RuntimeError(f"clip {i} has no file path")
        if not Path(p).is_file():
            raise RuntimeError(f"clip {i} file does not exist: {p}")


def _render_settings(job_id: str, sb: dict, req: dict) -> dict:
    out_dir = OUTPUT_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)
    scenes = sb["scenes"]
    mode = req["voice_mode"]
    return {
        "aspect_ratio": sb["aspect_ratio"],
        "resolution": sb["resolution"],
        "duration": sb["total_duration"],
        "art_style": sb["art_style"],
        "voice_mode": mode,
        "voice_settings": req.get("voice_settings"),
        "scene_durations": [s["duration"] for s in scenes],
        "narration": ([{"scene": s["index"], "start": s["start_time"], "duration": s["duration"], "text": s["narration"]}
                       for s in scenes if s.get("narration")] if mode == "ai" else []),
        "output_dir": str(out_dir),
    }


async def _render(job_id: str, sb: dict, clips: list, audio_path: Optional[str], req: dict) -> None:
    render = _load("render")
    fn = getattr(render, "render_video", None)
    if not callable(fn):
        raise RuntimeError("render.py does not define render_video")
    raw = await _call(fn, job_id, clips, _render_settings(job_id, sb, req), audio_path=audio_path)

    path = _clip_path(raw)
    if isinstance(raw, dict):
        for k in ("output_path",):
            if path is None and isinstance(raw.get(k), (str, Path)):
                path = str(raw[k])
    if path is None:
        raise RuntimeError("render_video did not return an output path")
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        raise RuntimeError(f"render_video reported success but the file is missing or empty: {path}")
    if p.suffix.lower() != ".mp4":
        raise RuntimeError(f"render_video did not produce an MP4 file: {p.name}")

    audio_applied = bool(audio_path) or (isinstance(raw, dict) and bool(raw.get("audio_applied") or raw.get("has_audio")))
    if req["voice_mode"] == "ai" and not audio_applied:
        add_issue(job_id, "warnings", "audio",
                  "AI voice was requested but no synthesized audio was applied: the narration script is in the "
                  "storyboard, but the video has no voice track. Upload audio via POST /api/jobs/{id}/audio.")
    info = {
        "format": "mp4",
        "filename": f"video_{job_id[:8]}.mp4",
        "size_bytes": p.stat().st_size,
        "duration_seconds": sb["total_duration"],
        "aspect_ratio": sb["aspect_ratio"],
        "resolution": sb["resolution"],
        "has_audio": audio_applied,
        "download_url": f"/api/jobs/{job_id}/video",
    }
    db_update(job_id, status="completed", progress=100, current_scene=None, video_path=str(p), result=info)


def _progress_callback(job_id: str, total: int):
    def cb(current_scene: int, fraction: float = 0.0) -> None:
        try:
            cur = min(max(int(current_scene), 1), total)
            frac = min(max(float(fraction or 0.0), 0.0), 1.0)
            prog = 15 + int(70 * ((cur - 1) + frac) / total)
            job = db_get(job_id)
            if job and job["status"] == "generating":
                db_update(job_id, current_scene=cur, progress=max(job["progress"], min(prog, 84)))
        except Exception:  # never let progress reporting break generation
            log.exception("progress callback failed")
    return cb


async def run_job(job_id: str) -> None:
    stage = "queued"
    try:
        async with _sem:
            req = db_get(job_id)["request"]
            stage = "planning"
            db_update(job_id, status="planning", progress=2)
            sb = await planner.create_storyboard(
                prompt=req["prompt"], duration=req["duration"], aspect_ratio=req["aspect_ratio"],
                resolution=req["resolution"], art_style=req["art_style"],
                voice_enabled=req["voice_mode"] == "ai", voice_settings=req.get("voice_settings"))
            total = len(sb["scenes"])
            db_update(job_id, storyboard=sb, total_scenes=total, current_scene=1, status="generating", progress=15)
            if sb.get("is_fallback"):
                add_issue(job_id, "warnings", "planning", sb["notice"])

            stage = "generating"
            video = _load("video")
            gen = getattr(video, "generate_video", None)
            if not callable(gen):
                raise RuntimeError("video.py does not define generate_video")
            kwargs = {}
            if "progress_callback" in inspect.signature(gen).parameters:
                kwargs["progress_callback"] = _progress_callback(job_id, total)
            clips = await _call(gen, sb, job_id, **kwargs)
            _check_clips(clips, total)
            db_update(job_id, clips=clips, progress=84, current_scene=None)

            stage = "rendering"
            audio = begin_render(job_id)
            await _render(job_id, sb, list(clips), audio, req)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("job %s failed during %s", job_id, stage)
        add_issue(job_id, "errors", stage, f"{type(e).__name__}: {e}")
        db_update(job_id, status="failed")


async def run_rerender(job_id: str) -> None:
    """Re-render a completed job with newly uploaded audio. On failure the previous video is kept."""
    try:
        async with _sem:
            job = db_get(job_id)
            await _render(job_id, job["storyboard"], job["clips"], job["audio_path"], job["request"])
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("re-render %s failed", job_id)
        add_issue(job_id, "errors", "rendering", f"Re-render with uploaded audio failed: {type(e).__name__}: {e}")
        db_update(job_id, status="completed", progress=100)


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# --------------------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(_: FastAPI):
    global _sem
    logging.basicConfig(level=logging.INFO)
    db_init()
    _sem = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    yield
    for t in list(_tasks):
        t.cancel()


app = FastAPI(title="Text-to-Video Backend", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"])


@app.exception_handler(Exception)
async def _unhandled(_, exc: Exception):
    log.exception("unhandled error: %s", exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


def _require_job(job_id: str) -> dict:
    job = db_get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job


@app.get("/api/options")
async def options():
    return {
        "art_styles": planner.list_art_styles(),
        "aspect_ratios": list(planner.ASPECT_RATIOS),
        "resolutions": list(planner.RESOLUTIONS),
        "duration": {"min": planner.MIN_DURATION, "max": planner.MAX_DURATION},
        "voice_modes": ["none", "ai", "upload"],
        "audio_extensions": sorted(AUDIO_EXTENSIONS),
        "max_audio_mb": MAX_AUDIO_BYTES // (1024 * 1024),
    }


@app.get("/api/health")
async def health():
    return {
        "gemini_configured": planner.gemini_configured(),
        "gemini_model": planner.gemini_model(),
        "ffmpeg_found": shutil.which("ffmpeg") is not None,
        "ffprobe_found": shutil.which("ffprobe") is not None,
    }


@app.post("/api/generate", status_code=202)
async def generate(req: GenerateRequest):
    data = req.model_dump()
    if req.voice_mode == "ai" and not req.voice_settings:
        data["voice_settings"] = VoiceSettings().model_dump()
    elif req.voice_mode == "none":
        data["voice_settings"] = None
    job_id = uuid.uuid4().hex
    db_create(job_id, data)
    _spawn(run_job(job_id))
    return {"job_id": job_id, "status": "queued",
            "status_url": f"/api/jobs/{job_id}", "result_url": f"/api/jobs/{job_id}/result"}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str = PathParam(..., pattern=JOB_ID_PATTERN)):
    j = _require_job(job_id)
    return {
        "job_id": j["id"], "status": j["status"], "current_scene": j["current_scene"],
        "total_scenes": j["total_scenes"], "progress": j["progress"],
        "errors": j["errors"], "warnings": j["warnings"], "storyboard": j["storyboard"],
        "request": j["request"], "audio_uploaded": bool(j["audio_path"]),
        "created_at": j["created_at"], "updated_at": j["updated_at"],
    }


@app.get("/api/jobs/{job_id}/result")
async def get_result(job_id: str = PathParam(..., pattern=JOB_ID_PATTERN)):
    j = _require_job(job_id)
    if j["status"] != "completed" or not j["result"]:
        raise HTTPException(409, {"message": "Result is not available", "status": j["status"],
                                  "progress": j["progress"], "errors": j["errors"]})
    return {"job_id": j["id"], "status": "completed", "video": j["result"],
            "title": (j["storyboard"] or {}).get("title"), "warnings": j["warnings"], "errors": j["errors"]}


@app.get("/api/jobs/{job_id}/video")
async def download_video(job_id: str = PathParam(..., pattern=JOB_ID_PATTERN)):
    j = _require_job(job_id)
    if j["status"] != "completed" or not j["video_path"]:
        raise HTTPException(409, f"Video is not available (status: {j['status']})")
    p = Path(j["video_path"])
    if not p.is_file():
        raise HTTPException(410, "Rendered file no longer exists on disk")
    return FileResponse(p, media_type="video/mp4", filename=f"video_{job_id[:8]}.mp4")


def _sniff_audio(h: bytes, ext: str) -> bool:
    if ext == ".mp3":
        return h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0)
    if ext == ".wav":
        return h[:4] == b"RIFF" and h[8:12] == b"WAVE"
    if ext == ".ogg":
        return h[:4] == b"OggS"
    if ext == ".flac":
        return h[:4] == b"fLaC"
    if ext == ".m4a":
        return h[4:8] == b"ftyp"
    if ext == ".aac":
        return h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xF0) == 0xF0)
    return False


async def _probe_audio(path: Path) -> dict:
    if not shutil.which("ffprobe"):
        return {"duration_seconds": None, "validated_with_ffprobe": False}

    def run():
        return subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_type:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=20)
    try:
        r = await asyncio.to_thread(run)
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "Audio validation timed out") from None
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    if r.returncode != 0 or not data.get("streams"):
        raise HTTPException(422, "File is not a readable audio file")
    try:
        dur = float(data["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        dur = None
    if dur is not None and dur <= 0:
        raise HTTPException(422, "Audio file has no duration")
    return {"duration_seconds": dur, "validated_with_ffprobe": True}


@app.post("/api/jobs/{job_id}/audio")
async def upload_audio(job_id: str = PathParam(..., pattern=JOB_ID_PATTERN), file: UploadFile = File(...)):
    job = _require_job(job_id)
    if job["status"] not in AUDIO_UPLOAD_STATES:
        raise HTTPException(409, f"Audio cannot be uploaded while job is '{job['status']}'")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXTENSIONS:
        raise HTTPException(415, f"Unsupported audio type. Allowed: {', '.join(sorted(AUDIO_EXTENSIONS))}")

    dest_dir = UPLOAD_DIR / job_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / f"audio_{uuid.uuid4().hex[:8]}{ext}"  # server-chosen name; client filename is never used
    tmp = final.with_name(final.name + ".part")
    size, head = 0, b""
    try:
        with open(tmp, "wb") as out:
            while chunk := await file.read(1 << 20):
                head = head or chunk[:16]
                size += len(chunk)
                if size > MAX_AUDIO_BYTES:
                    raise HTTPException(413, f"Audio file exceeds {MAX_AUDIO_BYTES // (1024 * 1024)} MB limit")
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, "Uploaded file is empty")
        if not _sniff_audio(head, ext):
            raise HTTPException(415, "File content does not match its audio extension")
        meta = await _probe_audio(tmp)
        tmp.replace(final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    try:
        prev_status, prev_audio = attach_audio(job_id, final)
    except BaseException:
        final.unlink(missing_ok=True)
        raise
    if prev_audio and prev_audio != str(final):
        old = Path(prev_audio)
        if old.parent == dest_dir:
            old.unlink(missing_ok=True)

    rerender = prev_status == "completed"
    if rerender:
        _spawn(run_rerender(job_id))
    return {
        "job_id": job_id, "status": "rendering" if rerender else prev_status,
        "audio": {"size_bytes": size, "extension": ext, **meta},
        "message": ("Audio accepted; re-rendering the video with your audio."
                    if rerender else "Audio accepted; it will be used when the video is rendered."),
    }


async def _probe_video(path: Path) -> None:
    if not shutil.which("ffprobe"):
        return

    def run():
        return subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_type", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
    try:
        r = await asyncio.to_thread(run)
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "Video validation timed out") from None
    try:
        streams = json.loads(r.stdout or "{}").get("streams")
    except json.JSONDecodeError:
        streams = None
    if r.returncode != 0 or not streams:
        raise HTTPException(422, "File is not a readable video")


@app.post("/api/jobs/{job_id}/import-clips")
async def import_clips_endpoint(job_id: str = PathParam(..., pattern=JOB_ID_PATTERN),
                                files: list[UploadFile] = File(...)):
    """Import user-supplied MP4 clips (one per scene, in scene order) via video.import_clips()."""
    job = _require_job(job_id)
    if job["status"] in ACTIVE_STATES:
        raise HTTPException(409, f"Clips cannot be imported while job is '{job['status']}'")
    storyboard = job["storyboard"]
    expected = len(storyboard["scenes"]) if storyboard else None
    if not files:
        raise HTTPException(400, "No files uploaded")
    if len(files) > planner.MAX_SCENES:
        raise HTTPException(422, f"At most {planner.MAX_SCENES} clips can be imported")
    if expected is not None and len(files) != expected:
        raise HTTPException(422, f"Expected {expected} clips (one per scene, in scene order), got {len(files)}")

    tmp_dir = TMP_DIR / f"{job_id}_{uuid.uuid4().hex[:8]}"
    try:
        tmp_dir.mkdir(parents=True)
        paths: list[str] = []
        for i, up in enumerate(files, 1):
            name = up.filename or f"file {i}"
            if Path(name).suffix.lower() != ".mp4":
                raise HTTPException(415, f"'{_safe(name)[:80]}' is not an .mp4 file")
            dest = tmp_dir / f"clip_{i:03d}.mp4"  # server-chosen name; client filename is never used
            size, head = 0, b""
            with open(dest, "wb") as out:
                while chunk := await up.read(1 << 20):
                    head = head or chunk[:16]
                    size += len(chunk)
                    if size > MAX_CLIP_BYTES:
                        raise HTTPException(413, f"Clip {i} exceeds {MAX_CLIP_BYTES // (1024 * 1024)} MB limit")
                    out.write(chunk)
            if size == 0:
                raise HTTPException(400, f"Clip {i} is empty")
            if head[4:8] != b"ftyp":
                raise HTTPException(415, f"Clip {i} content is not an MP4 file")
            await _probe_video(dest)
            paths.append(str(dest))

        video = _load_or_500("video")
        fn = getattr(video, "import_clips", None)
        if not callable(fn):
            raise HTTPException(500, "video.py does not define import_clips")
        try:
            inspect.signature(fn).bind(job_id, paths, storyboard=storyboard)
        except TypeError as e:
            raise HTTPException(500, f"video.import_clips has an incompatible signature: {e}") from None
        try:
            clips = await _call(fn, job_id, paths, storyboard=storyboard)
        except HTTPException:
            raise
        except ValueError as e:
            raise HTTPException(422, f"import_clips rejected the clips: {_safe(e)}") from None
        except Exception as e:
            log.exception("import_clips failed for job %s", job_id)
            raise HTTPException(500, f"import_clips failed: {type(e).__name__}: {_safe(e)}") from None

        try:
            _check_clips(clips, expected if expected is not None else len(files))
            clip_paths = [_clip_path(c) for c in clips]
            for cp in clip_paths:
                if Path(cp).resolve().is_relative_to(tmp_dir.resolve()):
                    raise RuntimeError("import_clips returned a path inside the temporary upload directory")
        except RuntimeError as e:
            raise HTTPException(500, f"import_clips returned invalid clips: {e}") from None

        status = store_clips(job_id, list(clips))
        return {"job_id": job_id, "status": status, "count": len(clip_paths), "clips": clip_paths,
                "message": "Clips imported and stored on the job. No re-render was started."}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)