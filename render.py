"""backend/render.py - FFmpeg clip assembly (stdlib only; needs ffmpeg + ffprobe on PATH).

Public API
    render_video(job_id, clips, settings, audio_path=None) -> (output_path: str, metadata: dict)
    Raises RenderError (.to_dict()) on any failure; never returns a missing/invalid file.

Environment: VIDEO_OUTPUT_DIR (same as video.py; clips must live under it), FFMPEG_BIN, FFPROBE_BIN.
Output: <VIDEO_OUTPUT_DIR>/<job_id>/final.mp4

settings (pass the same dict as storyboard["settings"], plus optional keys below)
    aspect_ratio "16:9|9:16|1:1|custom", resolution (short side, default 720), width/height,
    custom_width/custom_height/custom_aspect_ratio, fps (default 24)
    duration            requested total seconds (5-60); used when scene_durations is absent
    scene_durations     [seconds per scene]; clips are fitted to these (stretch <=15%, else trim/hold)
    fit_mode            "crop" (default, fills frame) | "pad" (letterbox)
    transition          "none" (default) | "dip" (via black, keeps exact timing) |
                        xfade name: fade, dissolve, wipeleft, wiperight, slideleft, slideright,
                        circleopen, fadeblack (overlap; clips are extended so total stays exact)
    transition_duration 0.1-2.0 (default 0.5)
    subtitles           path to .srt/.vtt/.ass  OR  list of {"start","end","text"} (seconds)
    audio_volume (1.0), audio_start (s into the track), audio_loop (False), audio_fade_out (1.0)
Clip audio is discarded; only the user-supplied track is used.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

log = logging.getLogger("render")

MIN_TOTAL, MAX_TOTAL = 5.0, 60.0
STRETCH_LIMIT = 0.15
XFADES = {"fade", "dissolve", "wipeleft", "wiperight", "slideleft", "slideright", "circleopen", "fadeblack"}
SUB_EXT = {".srt", ".vtt", ".ass"}
SUB_STYLE = "FontSize=16,Outline=1,MarginV=20"
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class RenderError(Exception):
    def __init__(self, code, message, action=""):
        super().__init__(message)
        self.code, self.message, self.action = code, message, action

    def to_dict(self):
        return {"code": self.code, "message": self.message, "action": self.action}


# ----------------------------------------------------------------- subprocess
def _bin(env, default):
    return os.environ.get(env, default)


def _run(cmd, cwd=None, timeout=1800):
    """Argument-list only, shell never involved; user text never becomes part of a command string."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, shell=False)
    except FileNotFoundError:
        raise RenderError("ffmpeg_missing", f"'{cmd[0]}' not found.", "Install FFmpeg and add it to PATH "
                          "(or set FFMPEG_BIN / FFPROBE_BIN).") from None
    except subprocess.TimeoutExpired:
        raise RenderError("ffmpeg_timeout", f"FFmpeg exceeded {timeout}s.") from None
    if p.returncode != 0:
        raise RenderError("ffmpeg_failed", f"FFmpeg failed (exit {p.returncode}): {p.stderr.strip()[-600:]}")
    return p.stdout


def _ff(*args, cwd=None):
    return _run([_bin("FFMPEG_BIN", "ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *args], cwd)


def _probe(path, audio=False):
    sel = "a:0" if audio else "v:0"
    ent = "stream=codec_type,width,height,avg_frame_rate:format=duration"
    out = _run([_bin("FFPROBE_BIN", "ffprobe"), "-v", "error", "-select_streams", sel, "-show_entries", ent,
                "-of", "json", str(path)], timeout=120)
    try:
        d = json.loads(out or "{}")
        s = d["streams"][0]
        dur = float(d["format"]["duration"])
    except (KeyError, IndexError, ValueError):
        raise RenderError("input_invalid", f"{Path(path).name} has no readable {'audio' if audio else 'video'} "
                          "stream.") from None
    if dur <= 0:
        raise RenderError("input_invalid", f"{Path(path).name} has zero duration.")
    return {"duration": dur, "width": int(s.get("width") or 0), "height": int(s.get("height") or 0)}


def _filters():
    return _run([_bin("FFMPEG_BIN", "ffmpeg"), "-hide_banner", "-filters"], timeout=30)


# ----------------------------------------------------------------- settings
def _dims(st):
    def even(v):
        return max(2, int(round(v / 2)) * 2)

    if st.get("width") and st.get("height"):
        w, h = float(st["width"]), float(st["height"])
    else:
        ar = str(st.get("aspect_ratio", "16:9")).lower()
        if ar == "custom":
            if st.get("custom_width") and st.get("custom_height"):
                return even(float(st["custom_width"])), even(float(st["custom_height"]))
            ar = st.get("custom_aspect_ratio") or ""
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[:xX/]\s*(\d+(?:\.\d+)?)\s*", str(ar))
        if not m or float(m[1]) <= 0 or float(m[2]) <= 0:
            raise RenderError("invalid_settings", f"Invalid aspect ratio '{ar}'.", "Use 16:9, 9:16, 1:1 or custom.")
        a, b, res = float(m[1]), float(m[2]), float(st.get("resolution", 720))
        w, h = (res * a / b, res) if a >= b else (res, res * b / a)
    if not (16 <= w <= 3840 and 16 <= h <= 3840):
        raise RenderError("invalid_settings", f"Output size {int(w)}x{int(h)} is out of range (16-3840).")
    return even(w), even(h)


def _num(st, key, default, lo, hi):
    try:
        v = float(st.get(key, default))
    except (TypeError, ValueError):
        raise RenderError("invalid_settings", f"'{key}' must be a number.") from None
    if not lo <= v <= hi:
        raise RenderError("invalid_settings", f"'{key}' must be between {lo} and {hi}.")
    return v


def _srt_time(t):
    ms = int(round(max(0.0, float(t)) * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def _prepare_subtitles(sub, tmp):
    """Copy/write subtitles to tmp/subs.<ext> so the filter uses a fixed relative name (no escaping)."""
    if isinstance(sub, (str, os.PathLike)):
        p = Path(sub)
        if not p.is_file() or p.suffix.lower() not in SUB_EXT:
            raise RenderError("subtitles_invalid", f"Subtitle file missing or not .srt/.vtt/.ass: {p.name}")
        dest = tmp / f"subs{p.suffix.lower()}"
        shutil.copyfile(p, dest)
        return dest.name
    if isinstance(sub, list) and sub:
        lines = []
        try:
            for n, c in enumerate(sub, 1):
                text = str(c["text"]).replace("\r", "").strip()
                lines += [str(n), f"{_srt_time(c['start'])} --> {_srt_time(c['end'])}", text, ""]
        except (KeyError, TypeError, ValueError):
            raise RenderError("subtitles_invalid", "Each cue needs numeric start/end and text.") from None
        (tmp / "subs.srt").write_text("\n".join(lines), "utf-8")
        return "subs.srt"
    raise RenderError("subtitles_invalid", "subtitles must be a file path or a list of cues.")


# ----------------------------------------------------------------- pipeline steps
def _plan_targets(infos, st, td, mode, warnings):
    n = len(infos)
    actual = [i["duration"] for i in infos]
    sd = st.get("scene_durations")
    if sd:
        if not isinstance(sd, list) or len(sd) != n or not all(isinstance(x, (int, float)) and x > 0 for x in sd):
            raise RenderError("invalid_settings", f"scene_durations must list {n} positive numbers.")
        targets = [float(x) for x in sd]
        expected = sum(targets)
        if st.get("duration") and abs(float(st["duration"]) - expected) > 0.5:
            warnings.append(f"duration ({st['duration']}s) differs from scene_durations total ({expected:.1f}s); "
                            "scene_durations used.")
    elif st.get("duration"):
        expected = _num(st, "duration", 0, MIN_TOTAL, MAX_TOTAL)
        targets = [a * expected / sum(actual) for a in actual]
    else:
        targets, expected = actual[:], sum(actual)
    if not (MIN_TOTAL - 0.05 <= expected <= MAX_TOTAL + 0.05):
        raise RenderError("duration_out_of_range", f"Total duration {expected:.1f}s is outside "
                          f"{MIN_TOTAL:.0f}-{MAX_TOTAL:.0f}s.", "Adjust scene durations or clips.")
    if mode == "xfade":  # overlap shortens output by td per join; extend later clips to compensate
        targets = [t + (td if i else 0) for i, t in enumerate(targets)]
    return targets, expected


def _normalize(src, dst, info, target, w, h, fps, crop, fade_in, fade_out, td):
    ratio = target / info["duration"]
    vf, eff = [], info["duration"]
    if abs(ratio - 1) > 0.005 and abs(ratio - 1) <= STRETCH_LIMIT:
        vf.append(f"setpts={ratio:.6f}*PTS")
        eff = target
    vf += [f"fps={fps:g}", f"scale={w}:{h}:force_original_aspect_ratio={'increase' if crop else 'decrease'}"]
    vf.append(f"crop={w}:{h}" if crop else f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
    vf += ["setsar=1", "format=yuv420p"]
    if target > eff + 1.0 / fps:
        vf.append(f"tpad=stop_mode=clone:stop_duration={target - eff:.3f}")
    if fade_in:
        vf.append(f"fade=t=in:st=0:d={td:.3f}")
    if fade_out:
        vf.append(f"fade=t=out:st={max(0.0, target - td):.3f}:d={td:.3f}")
    _ff("-i", str(src), "-vf", ",".join(vf), "-t", f"{target:.3f}", "-an", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", str(dst))


def _merge(norm, tmp, mode, td, name):
    out = tmp / "merged.mp4"
    if len(norm) == 1:
        shutil.copyfile(norm[0], out)
    elif mode == "xfade":
        durs = [_probe(p)["duration"] for p in norm]
        parts, prev, acc = [], "0:v", durs[0]
        for i in range(1, len(norm)):
            parts.append(f"[{prev}][{i}:v]xfade=transition={name}:duration={td:.3f}:offset={acc - td:.3f}[v{i}]")
            prev, acc = f"v{i}", acc + durs[i] - td
        args = [a for p in norm for a in ("-i", str(p))]
        _ff(*args, "-filter_complex", ";".join(parts), "-map", f"[{prev}]", "-an", "-c:v", "libx264",
            "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", str(out))
    else:  # identical codec/size/fps -> lossless concat
        (tmp / "list.txt").write_text("".join(f"file '{p.name}'\n" for p in norm), "utf-8")
        _ff("-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out), cwd=str(tmp))
    return out


def _finalize(merged, out, dur, sub_name, audio, st, tmp):
    cmd, fc, vmap = ["-i", str(merged)], [], "0:v:0"
    if sub_name:
        fc.append(f"[0:v]subtitles={sub_name}:force_style='{SUB_STYLE}'[vs]")
        vmap = "[vs]"
    if audio:
        start = _num(st, "audio_start", 0, 0, 86400)
        vol = _num(st, "audio_volume", 1.0, 0, 4)
        fade = min(_num(st, "audio_fade_out", 1.0, 0, 10), dur)
        chain = ["aformat=sample_rates=48000:channel_layouts=stereo", f"volume={vol:.3f}"]
        if st.get("audio_loop"):
            chain.append("aloop=loop=-1:size=2147483647")
        chain += [f"atrim=0:{dur:.3f}", "asetpts=PTS-STARTPTS", f"apad=whole_dur={dur:.3f}"]
        if fade > 0:
            chain.append(f"afade=t=out:st={max(0.0, dur - fade):.3f}:d={fade:.3f}")
        cmd += ["-ss", f"{start:.3f}", "-i", str(audio)]
        fc.append("[1:a]" + ",".join(chain) + "[a]")
    if fc:
        cmd += ["-filter_complex", ";".join(fc)]
    cmd += ["-map", vmap]
    cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"] if audio else ["-an"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"] if sub_name \
        else ["-c:v", "copy"]
    cmd += ["-t", f"{dur:.3f}", "-movflags", "+faststart", str(out)]
    _ff(*cmd, cwd=str(tmp))


# ----------------------------------------------------------------- public
def render_video(job_id, clips, settings, audio_path=None):
    """Merge ordered clips into <job_dir>/final.mp4. Returns (output_path, metadata)."""
    started, warnings = time.time(), []
    if not isinstance(job_id, str) or not _SAFE_ID.match(job_id):
        raise RenderError("invalid_job_id", "job_id must match [A-Za-z0-9_-]{1,64}.")
    st = dict(settings or {})
    if not clips or not isinstance(clips, (list, tuple)):
        raise RenderError("no_clips", "No clips were provided to render.", "Run generate_video first.")
    root = Path(os.environ.get("VIDEO_OUTPUT_DIR", "storage/jobs")).resolve()
    job_dir = root / job_id
    paths = []
    for c in clips:
        p = Path(str(c)).resolve()
        if root not in p.parents:
            raise RenderError("clip_outside_root", f"Clip is outside VIDEO_OUTPUT_DIR ({root}): {p.name}",
                              "Pass the paths returned by generate_video.")
        if not p.is_file():
            raise RenderError("clip_missing", f"Clip not found: {p.name}", "Regenerate the failed scene.")
        paths.append(p)
    if audio_path:
        audio = Path(str(audio_path)).resolve()
        if not audio.is_file():
            raise RenderError("audio_invalid", f"Audio file not found: {audio.name}")
        _probe(audio, audio=True)
    else:
        audio = None

    w, h = _dims(st)
    fps = _num(st, "fps", 24, 1, 60)
    crop = str(st.get("fit_mode", "crop")).lower() != "pad"
    td = _num(st, "transition_duration", 0.5, 0.1, 2.0)
    tr = str(st.get("transition") or "none").lower()
    if tr not in {"none", "dip"} | XFADES:
        raise RenderError("invalid_settings", f"Unknown transition '{tr}'.",
                          f"Use none, dip or one of {sorted(XFADES)}.")
    infos = [_probe(p) for p in paths]
    mode = "none"
    if len(paths) > 1 and tr != "none":
        mode = "dip" if tr == "dip" else "xfade"
        if mode == "xfade" and "xfade" not in _filters():
            warnings.append("This FFmpeg build lacks the xfade filter; using hard cuts.")
            mode = "none"
    targets, expected = _plan_targets(infos, st, td, mode, warnings)
    if mode != "none" and td > 0.5 * min(targets):
        td = max(0.1, 0.5 * min(targets))
        warnings.append(f"transition_duration reduced to {td:.2f}s to fit the shortest clip.")
        if mode == "xfade":  # targets were planned with the old td; replan
            targets, expected = _plan_targets(infos, st, td, mode, [])
    for i, (t, a) in enumerate(zip(targets, (x["duration"] for x in infos))):
        if abs(t / a - 1) > STRETCH_LIMIT:
            warnings.append(f"Clip {i + 1}: {a:.1f}s source fitted to {t:.1f}s by "
                            f"{'trimming' if t < a else 'holding the last frame'}.")

    tmp = job_dir / f"tmp_render_{uuid.uuid4().hex[:8]}"
    partial, final = job_dir / "final.partial.mp4", job_dir / "final.mp4"
    try:
        tmp.mkdir(parents=True)
        sub_name = None
        if st.get("subtitles"):
            if "subtitles" not in _filters():
                raise RenderError("subtitles_unsupported", "This FFmpeg build lacks the subtitles filter (libass).",
                                  "Install an FFmpeg build with libass or omit subtitles.")
            sub_name = _prepare_subtitles(st["subtitles"], tmp)
        norm = []
        for i, (src, info, tgt) in enumerate(zip(paths, infos, targets)):
            dst = tmp / f"norm_{i:03d}.mp4"
            _normalize(src, dst, info, tgt, w, h, fps, crop,
                       mode == "dip" and i > 0, mode == "dip" and i < len(paths) - 1, td)
            norm.append(dst)
        merged = _merge(norm, tmp, mode, td, tr if mode == "xfade" else "")
        merged_dur = _probe(merged)["duration"]
        if abs(merged_dur - expected) > 0.5:
            warnings.append(f"Merged length {merged_dur:.2f}s differs from planned {expected:.2f}s.")
        _finalize(merged, partial, min(expected, merged_dur),
                  sub_name, audio, st, tmp)
        out = _probe(partial)
        if out["duration"] < MIN_TOTAL - 0.25 or out["duration"] > MAX_TOTAL + 0.5:
            raise RenderError("duration_out_of_range", f"Output is {out['duration']:.2f}s; allowed "
                              f"{MIN_TOTAL:.0f}-{MAX_TOTAL:.0f}s.")
        delta = out["duration"] - expected
        if abs(delta) > 1.0:
            raise RenderError("duration_mismatch", f"Output is {out['duration']:.2f}s but {expected:.2f}s was "
                              "requested.", "Check the source clip lengths.")
        if abs(delta) > 0.2:
            warnings.append(f"Output duration off target by {delta:+.2f}s.")
        if (out["width"], out["height"]) != (w, h):
            raise RenderError("output_invalid", f"Output is {out['width']}x{out['height']}, expected {w}x{h}.")
        os.replace(partial, final)
        meta = {"job_id": job_id, "output_path": str(final), "width": w, "height": h, "fps": fps,
                "duration": round(out["duration"], 3), "expected_duration": round(expected, 3),
                "duration_delta": round(delta, 3), "clip_count": len(paths), "transition": tr if mode != "none" else "none",
                "has_audio": audio is not None, "has_subtitles": bool(sub_name),
                "size_bytes": final.stat().st_size, "warnings": warnings,
                "render_seconds": round(time.time() - started, 2)}
        return str(final), meta
    except RenderError:
        raise
    except OSError as e:
        raise RenderError("io_error", f"File error during render: {e}") from e
    finally:
        partial.unlink(missing_ok=True)
        if tmp.parent == job_dir and tmp.name.startswith("tmp_render_"):
            shutil.rmtree(tmp, ignore_errors=True)
