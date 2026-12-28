# Brainrot Autopsy

A local FastAPI + Gemini web app that dissects short-form videos—uploaded clips, public YouTube videos/Shorts, or public Instagram Reels—and returns a structured forensic breakdown: hook, core idea, honest brainrot score (1–10), shot-by-shot cues, recreation steps, remix idea, audio/caption notes, and a fill-in-the-blank script template.

> **Bring Your Own Key (BYOK):** This repository does not include an API key. Every user runs it locally with their own Gemini API key stored in a gitignored `.env` file.

---

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Request Pipelines](#request-pipelines)
- [Project Structure](#project-structure)
- [Tech Stack](#tech-stack)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Environment Variables](#environment-variables)
- [API Reference](#api-reference)
- [Customization Guide](#customization-guide)
- [Security, Privacy & Known Limits](#security-privacy--known-limits)
- [Troubleshooting](#troubleshooting)
- [Roadmap Ideas](#roadmap-ideas)
- [Usage Note](#usage-note)

---

## Features

- **Three input modes** from a single tabbed UI:
  - **Upload Specimen:** Drag-and-drop or browse local video files (`.mp4`, `.mov`, `.avi`, `.webm`, `.mpeg`, `.mpg`, `.wmv`, `.flv`, up to 100 MB).
  - **YouTube Link:** Paste a public `https://` YouTube video or Shorts URL (passed straight to Gemini without downloading locally).
  - **Instagram Link:** Paste a public `https://` Instagram Reel or post URL (fetched transiently via `yt-dlp`, then uploaded for analysis).
- **Structured JSON output** validated with Pydantic (`ReelConcept` + `ShotStep`), so the UI receives predictable fields.
- **Visual brainrot score meter** (`1–3` low, `4–6` mid, `7–10` high) paired with a one-line forensic verdict.
- **One-click Markdown export** via **Copy Report**.
- **Client-side history** of the 10 most recent autopsies saved in browser `localStorage` (`brainrot-autopsy-history`).
- **Stateless Gemini requests** (`store=False`) and automatic cleanup of both local temp files and remote Gemini Files API uploads.
- **Hardened local defaults** including strict HTTPS URL canonicalization, chunked upload size caps, restricted `yt-dlp` extractors, security headers, generic client-facing `502` errors, and XSS-safe DOM rendering (`textContent` / `createElement` / `replaceChildren`).

---

## Architecture

Brainrot Autopsy is intentionally small: **one FastAPI backend (`app.py`)** serving **one self-contained static frontend (`static/index.html`)**, with no database, no build step, and no separate JS bundler.

```mermaid
flowchart LR
    UI["Browser UI<br/>(static/index.html)"]

    subgraph API["FastAPI Backend (app.py)"]
        SEC["Security Headers Middleware<br/>nosniff · DENY · no-referrer"]
        UP["POST /analyze-upload<br/>Extension + 100 MB chunked save"]
        YT["POST /analyze-youtube<br/>HTTPS check + canonical URL"]
        IG["POST /analyze-instagram-url<br/>HTTPS check + yt-dlp temp download"]
        GEN["run_video_analysis()<br/>google-genai Interactions API<br/>store=False · JSON schema"]
        VAL["Pydantic Validation<br/>ReelConcept / ShotStep"]
    end

    FILES["Gemini Files API<br/>upload -> poll -> delete"]
    MODEL["Gemini Model<br/>(default: gemini-helium)"]
    LS["Browser localStorage<br/>last 10 reports"]

    UI -->|"multipart/form-data"| UP
    UI -->|"JSON { url }"| YT
    UI -->|"JSON { url }"| IG
    UP --> FILES
    IG -->|"local temp dir"| FILES
    FILES -->|"file URI + mime_type"| GEN
    YT -->|"canonical watch URL"| GEN
    GEN --> MODEL
    MODEL -->|"structured JSON"| VAL
    VAL -->|"ReelConcept JSON"| SEC
    SEC --> UI
    UI <--> LS
```

### Component Breakdown

| Layer | File | Responsibility |
| :--- | :--- | :--- |
| **Presentation** | `static/index.html` | Single-file dark-mode UI (CSS + vanilla JS). Handles tabs, drag-and-drop, client-side validation, loading states, report cards, score meter, Markdown copy, and `localStorage` history. Renders text exclusively with `textContent` to avoid HTML injection. |
| **HTTP & Security** | `app.py` (middleware & schemas) | Serves `/` and three `POST` endpoints. Adds `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer` on every response. Validates URL inputs (`max_length=2048`) and API responses via Pydantic. |
| **URL Normalization** | `parse_https_url`, `normalize_youtube_url`, `normalize_instagram_url` | Rejects non-HTTPS schemes, embedded credentials, non-443 ports, and disallowed hosts. Converts `youtu.be/<id>` and `/shorts/<id>` into `https://www.youtube.com/watch?v=<id>`, and strips tracking query params from Instagram links. |
| **Media Ingestion** | `save_upload_to_temp_file`, `build_ytdlp_options`, `find_downloaded_video` | Streams uploads in 1 MB chunks (stops at 100 MB with HTTP `413`). Runs `yt-dlp` inside a `tempfile.TemporaryDirectory()` with playlists disabled, generic extractor blocked, timeouts, and disk size re-checks. |
| **AI Analysis** | `get_gemini_client`, `wait_for_gemini_file`, `run_video_analysis`, `analyze_local_video_file` | Reads API key from `.env`, uploads local videos to Gemini's Files API, polls until processing finishes (2s interval, 180s timeout), calls `client.interactions.create(..., store=False)` with `ReelConcept.model_json_schema()`, and deletes the remote file in `finally`. |
| **Persistence** | Browser `localStorage` | Stores up to 10 reports locally under the key `brainrot-autopsy-history`. Nothing is persisted on the server. |

---

## Request Pipelines

1. **Uploaded video (`POST /analyze-upload`)**
   1. Checks the filename suffix against `ALLOWED_EXTENSIONS`.
   2. Streams the file to a system temp file in 1 MB chunks (`save_upload_to_temp_file`). Empty files return `400`; files over 100 MB abort immediately and return `413`.
   3. Uploads the temp file to Gemini's Files API and polls `client.files.get(...)` every 2 seconds (up to 180 seconds).
   4. Runs `client.interactions.create(...)` with `store=False` and `ANALYSIS_PROMPT`, then validates the JSON against `ReelConcept`.
   5. Deletes the remote Gemini file and the local temp file in `finally` blocks, even if an error occurs.

2. **YouTube URL (`POST /analyze-youtube`)**
   1. Validates `url` length (`<= 2048`), `https://` scheme, no userinfo/custom port, and allowed host (`youtube.com`, `www.youtube.com`, `m.youtube.com`, `youtu.be`).
   2. Extracts the video ID from `/watch?v=`, `/shorts/<id>`, or `youtu.be/<id>` and canonicalizes it to `https://www.youtube.com/watch?v=<id>`.
   3. Passes the canonical URL directly to `client.interactions.create(...)`—no local download required.

3. **Instagram URL (`POST /analyze-instagram-url`)**
   1. Validates `url` length (`<= 2048`), `https://` scheme, no userinfo/custom port, allowed host (`instagram.com`, `www.instagram.com`, `m.instagram.com`), and path matching `/(reel|reels|p)/<shortcode>/`.
   2. Strips query parameters into `https://www.instagram.com/<kind>/<shortcode>/`.
   3. Downloads the video into an auto-cleaned `TemporaryDirectory` using `yt-dlp` (`noplaylist: True`, `allowed_extractors: ["default", "-generic"]`, `max_filesize: 100 MB`, `socket_timeout: 15`, `retries: 2`, `restrictfilenames: True`).
      - If `ffmpeg` is found on `PATH`, `yt-dlp` downloads `bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b` and merges to MP4.
      - Otherwise it falls back to a pre-muxed format (`b[ext=mp4]/b`).
   4. Verifies the file resides inside the temp directory, has an allowed extension, and is `<= 100 MB` on disk (in case the server omitted `Content-Length`).
   5. Hands the file to the same `analyze_local_video_file()` pipeline as uploads.

---

## Project Structure

```text
brainrotautopsy/
├── app.py                # FastAPI server, URL/file guards, yt-dlp & Gemini pipeline
├── static/
│   └── index.html        # Single-file dark-mode frontend (HTML, CSS, vanilla JS)
├── requirements.txt      # Python dependencies
├── .env.example          # Safe template showing required environment variables
├── .gitignore            # Excludes .env, .venv/, __pycache__/, and temp files
└── README.md             # Project documentation
```

*(When you run the app locally, you will also create a `.env` file and a `.venv/` virtual environment—both are ignored by `.gitignore` and should not be committed.)*

---

## Tech Stack

| Component | Technology |
| :--- | :--- |
| Backend framework | FastAPI + Uvicorn |
| Validation & schemas | Pydantic |
| File upload parsing | `python-multipart` |
| Environment loading | `python-dotenv` |
| AI SDK & API | `google-genai` (v3.x, Interactions API + Files API) |
| Default model | `gemini-helium` (configurable via `GEMINI_MODEL`) |
| Instagram downloader | `yt-dlp` (+ optional `ffmpeg` on `PATH`) |
| Frontend | Vanilla HTML, CSS, JavaScript (zero build step) |

---

## Prerequisites

- **Python 3.11+** (required by `google-genai` 3.x)
- **A Gemini API key** from [Google AI Studio](https://aistudio.google.com/apikey) (a free tier is available without a credit card)
- *(Optional)* **`ffmpeg`** installed and available on your system `PATH` so `yt-dlp` can merge separate high-quality Instagram video and audio streams into MP4

---

## Quick Start

### 1. Clone the repository

*(If you forked or renamed the repo, replace the URL with your copy.)*

```bash
git clone [https://github.com/mannat-25/brainrotautopsy.git](https://github.com/mannat-25/brainrotautopsy.git)
cd brainrotautopsy
```

### 2. Create and activate a virtual environment

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure your API key

Copy `.env.example` to `.env`:

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

Open `.env` and paste your key from [Google AI Studio](https://aistudio.google.com/apikey):

```env
GEMINI_API_KEY=your_actual_gemini_api_key
GEMINI_MODEL=gemini-helium
```

*(Keep `.env` strictly local—`.gitignore` already excludes it from Git.)*

### 5. Run the server

```bash
uvicorn app:app --reload
```

Open **http://127.0.0.1:8000** in your browser. Interactive FastAPI docs are also available at **http://127.0.0.1:8000/docs**.

---

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `GEMINI_API_KEY` | Yes *(or `GOOGLE_API_KEY`)* | — | API key from Google AI Studio. Loaded via `python-dotenv`. |
| `GOOGLE_API_KEY` | Fallback | — | Checked if `GEMINI_API_KEY` is not set. |
| `GEMINI_MODEL` | No | `gemini-helium` | Gemini model ID passed to `client.interactions.create(...)`. |

---

## API Reference

### Endpoints

| Method | Path | Request Body | Success Response |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | None | `static/index.html` |
| `POST` | `/analyze-upload` | `multipart/form-data` with field `file` | `200 OK` (`ReelConcept` JSON) |
| `POST` | `/analyze-youtube` | `application/json`: `{"url": "https://..."}` | `200 OK` (`ReelConcept` JSON) |
| `POST` | `/analyze-instagram-url` | `application/json`: `{"url": "https://..."}` | `200 OK` (`ReelConcept` JSON) |

### Response Schema (`ReelConcept`)

```json
{
  "title": "string",
  "core_idea": "string",
  "hook": "string",
  "format_style": "string",
  "key_takeaways": ["string"],
  "visual_and_audio_notes": "string",
  "target_audience": "string",
  "brainrot_score": 7,
  "brainrot_verdict": "string",
  "why_it_works": "string",
  "remix_idea": "string",
  "recreate_steps": ["string"],
  "shot_breakdown": [
    {
      "timestamp": "00:00-00:03",
      "visual_shot": "string",
      "spoken_or_text": "string",
      "editing_cue": "string"
    }
  ],
  "script_template": "string",
  "audio_and_caption_style": "string"
}
```

### Error Status Codes

| Status | Cause |
| :--- | :--- |
| `400` | Unsupported file extension, empty file, invalid/non-HTTPS/disallowed URL, or Instagram link without a supported video (e.g., photo post/carousel). |
| `413` | Uploaded or downloaded video exceeds `MAX_UPLOAD_MB` (100 MB). |
| `422` | FastAPI validation error (e.g., missing JSON field or URL longer than 2048 characters). |
| `502` | Gemini API failure, schema validation failure, Files API timeout (`> 180s`), or `yt-dlp` download error (private/login-walled/deleted/blocked Reel). |
| `503` | Neither `GEMINI_API_KEY` nor `GOOGLE_API_KEY` is configured in `.env`. |

### Example CLI Calls

**Upload a local video:**
```bash
curl -X POST [http://127.0.0.1:8000/analyze-upload](http://127.0.0.1:8000/analyze-upload) \
  -F "file=@./sample.mp4"
```

**Analyze a YouTube Short:**
```bash
curl -X POST [http://127.0.0.1:8000/analyze-youtube](http://127.0.0.1:8000/analyze-youtube) \
  -H "Content-Type: application/json" \
  -d '{"url": "[https://www.youtube.com/shorts/VIDEO_ID](https://www.youtube.com/shorts/VIDEO_ID)"}'
```

**Windows PowerShell example:**
```powershell
Invoke-RestMethod -Method Post `
  -Uri "[http://127.0.0.1:8000/analyze-youtube](http://127.0.0.1:8000/analyze-youtube)" `
  -ContentType "application/json" `
  -Body '{"url": "[https://www.youtube.com/shorts/VIDEO_ID](https://www.youtube.com/shorts/VIDEO_ID)"}'
```

---

## Customization Guide

Everything configurable lives near the top of `app.py` or in one section of `static/index.html`:

- **Change the model:** Update `GEMINI_MODEL` in `.env` (no code edit needed) and restart Uvicorn.
- **Tune the analysis tone or instructions:** Edit the `ANALYSIS_PROMPT` string in `app.py`.
- **Add/remove output fields:** Update `ReelConcept` (or `ShotStep`) in `app.py`, update `ANALYSIS_PROMPT` if helpful, and render the new field inside `renderReport()` and `buildMarkdownReport()` in `static/index.html`.
- **Change the file size cap:** Update `MAX_UPLOAD_MB` in `app.py` (Gemini's Files API supports up to 2 GB per file).
- **Adjust supported extensions:** Update `ALLOWED_EXTENSIONS` in `app.py` and keep `ALLOWED_EXTENSIONS` + `#file-input[accept]` in `static/index.html` in sync.
- **Reorder cards or adjust styling:** Edit the CSS variables in `:root` and the card list inside `renderReport()` in `static/index.html`.

---

## Security, Privacy & Known Limits

- **Designed for local use, not direct public hosting:** There is no authentication, rate limiting, or concurrency cap in `app.py`. Avoid exposing `uvicorn app:app --reload` to the public internet (e.g., `--host 0.0.0.0`) without adding auth, per-IP rate limits, and a concurrency semaphore first.
- **Keep secrets out of Git:** Do not commit `.env`. Before pushing changes, check `git status` and confirm only `.env.example` is tracked.
- **Gemini data retention & privacy:**
  - `app.py` sets `store=False` on Interactions API requests (which otherwise retain interactions by default for 1 day on Free Tier and 55 days on Paid Tier).
  - Files uploaded via the Files API are normally stored for up to 48 hours; `app.py` explicitly deletes each uploaded file right after analysis finishes.
  - On **unpaid Free Tier quota** outside the EEA, Switzerland, and the UK, Google's Gemini API Additional Terms allow submitted content and responses to be used to improve products and read by human reviewers. Avoid submitting private, confidential, or sensitive videos on a Free Tier key.
- **Platform limits:**
  - Gemini's Free Tier caps YouTube URL input at **8 hours of video per day**.
  - Private, login-walled, or rate-limited Instagram Reels cannot be fetched via `yt-dlp`—download them yourself and use the **Upload Specimen** tab instead.
- **Minor local hardening trade-offs:**
  - File validation checks the filename extension rather than magic bytes (renamed non-video files fail at Gemini processing rather than locally).
  - Inline `<style>` and `<script>` tags keep the frontend single-file, which precludes a strict script/style `Content-Security-Policy` header until split into separate static assets.
  - Recent reports are stored unencrypted in `localStorage` on your browser profile.

---

## Troubleshooting

| Symptom / Error | Likely Cause & Fix |
| :--- | :--- |
| `503: Gemini API key is missing...` | `.env` doesn't exist, is in the wrong folder, or `GEMINI_API_KEY` is blank. Copy `.env.example` to `.env`, add your key, and restart Uvicorn. |
| `RuntimeError: Form data requires "python-multipart"` | Missing dependency. Run `pip install python-multipart` (or `pip install -r requirements.txt`) inside `.venv`. |
| `400: Unsupported video format...` | The file extension is not in `ALLOWED_EXTENSIONS` (for example `.mkv`). Convert to `.mp4` or add the format if Gemini supports it. |
| `413: Video exceeds the 100 MB upload limit.` | Compress/trim the video or raise `MAX_UPLOAD_MB` in `app.py`. |
| `502: Instagram could not provide this video...` | The Reel is private, login-walled, deleted, or blocked by Instagram. Try updating `yt-dlp` (`pip install -U yt-dlp`) or upload the file manually. |
| Instagram video downloads with lower quality or fails to merge | `ffmpeg` is not installed on your `PATH`. Install `ffmpeg` (optional) so `yt-dlp` can merge separate video and audio streams. |
| `502: The analysis service failed...` | Check the terminal running Uvicorn—full tracebacks are logged server-side (`logger.exception`). Common causes: invalid/revoked key, model quota limit, or a newly created key still propagating. |
| UI still shows old layout after editing `static/index.html` | Hard-refresh the browser (`Ctrl+Shift+R` on Windows/Linux, `Cmd+Shift+R` on macOS). |
| `google-genai` fails to install | Confirm you are on Python 3.11+ (`python --version`). |

---

## Roadmap Ideas

- Magic-byte file inspection before uploading to Gemini
- Externalize CSS/JS from `static/index.html` and add a strict `Content-Security-Policy` header
- Optional API token auth, rate limiting, and concurrency cap for self-hosted deployments
- Export reports as downloadable `.md` / `.json` files
- Batch queue or side-by-side comparison of two Reels

---

## Usage Note

Use this tool only with videos you own or have permission to analyze, and follow YouTube's and Instagram's terms of service when submitting links. Run `pip install -U yt-dlp` periodically if Instagram extraction breaks after platform changes.