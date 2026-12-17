# Video Maker — Text-to-Video AI

Generate short AI videos from text prompts: storyboard → clips → merged MP4.

## Features

- Durations: 5–60 seconds
- Aspect ratios: 16:9, 9:16, 1:1, custom
- Styles: Roblox, Anime, Animals, AI Humans, Minecraft, 3D Cartoon, Photorealistic, Fantasy, Cyberpunk, and more
- AI storyboard generation (Gemini)
- Multiple clips generated and auto-merged into one video
- Character consistency across clips
- Optional AI voice (gender, tone, accent, language) or no-voice mode
- Upload your own audio track instead of AI voice
- FFmpeg rendering to MP4

## Project Structure

```
video-maker/
├── frontend/
│   ├── index.html      # UI: prompt input, style/ratio/duration/voice controls
│   └── app.js           # Calls backend API, handles upload/preview/download
├── backend/
│   ├── main.py          # FastAPI/Flask entrypoint, routes, request orchestration
│   ├── planner.py       # Gemini-based storyboard planner (scenes, prompts, timing)
│   ├── video.py         # Clip generation via ComfyUI, character consistency logic
│   └── render.py        # FFmpeg: concatenation, audio mux, final MP4 export
├── requirements.txt
├── .env.example
└── README.md
```

## Module Responsibilities

- **frontend/index.html + app.js** — Collects prompt, ratio, duration, style, and voice settings; sends generation requests to the backend; polls job status; plays/downloads the final MP4.
- **backend/main.py** — API entrypoint. Receives requests, validates input, calls `planner.py` → `video.py` → `render.py` in sequence, returns job status/output path.
- **backend/planner.py** — Sends the user prompt to Gemini, gets back a structured storyboard (scene list, per-scene prompts, durations, character descriptions for consistency).
- **backend/video.py** — Sends each scene to ComfyUI for clip generation, applying the chosen style and character-consistency references; collects resulting clip files.
- **backend/render.py** — Uses FFmpeg to concatenate clips, mix in AI-generated or uploaded audio (or none), and export the final MP4 in the requested aspect ratio.

## Installation

```bash
# Backend
cd video-maker
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env       # then fill in your values

# Frontend
# No build step — open frontend/index.html directly, or serve it:
cd frontend
python -m http.server 5500
```

## Startup

```bash
# Start backend API
cd backend
python main.py
```

Then open the frontend (`frontend/index.html` or the served URL) in a browser. The frontend talks to the backend at the `HOST`/`PORT` set in `.env`.

## Gemini API Configuration

1. Get an API key from Google AI Studio.
2. Set `GEMINI_API_KEY` in `.env`.
3. Set `GEMINI_MODEL` to the model you want `planner.py` to use (e.g. a current Gemini text model — check Google's docs for the latest available model name).

Gemini is used only for storyboard/script planning (text in, structured scene plan out). It does not generate video or images itself.

## ComfyUI & GPU Requirements

- Actual clip generation runs through **ComfyUI**, which must be installed and running separately — this app only sends requests to it via `COMFYUI_URL`.
- ComfyUI requires a **compatible NVIDIA GPU** with sufficient VRAM for the models/workflows you configure (requirements vary by model — check your specific ComfyUI workflow's requirements).
- Without ComfyUI running and reachable, video generation will fail — there is no built-in fallback or CPU rendering path.
- FFmpeg (set via `FFMPEG_PATH`) is a separate requirement for merging/rendering, and does not need a GPU.

## How Generation & Merging Work

1. User submits a prompt + settings via the frontend.
2. `planner.py` calls Gemini to break the prompt into a scene-by-scene storyboard.
3. `video.py` sends each scene to ComfyUI, generating one clip per scene with consistent character references across scenes.
4. `render.py` concatenates all clips in order with FFmpeg, adds audio (AI voice, uploaded audio, or none) and exports the final MP4 in the target aspect ratio.
5. The backend returns the output file path/URL to the frontend for preview and download.

## Important Notes

- This README documents the intended architecture and data flow. Whether a given feature is fully implemented depends on the current state of the code in `backend/` and `frontend/` — check those files directly.
- Real video generation requires a working ComfyUI instance on compatible GPU hardware. Without it, this application cannot produce actual video output.
