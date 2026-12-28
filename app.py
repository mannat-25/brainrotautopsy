import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import ParseResult, parse_qs, quote, urlparse

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from google import genai
from google.genai.errors import APIError
from pydantic import BaseModel, Field, ValidationError
import yt_dlp
from yt_dlp.utils import DownloadError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
INDEX_HTML_PATH = BASE_DIR / "static" / "index.html"

MODEL_ID = os.getenv("GEMINI_MODEL", "gemini-helium")

# Cap uploads and yt-dlp downloads at 100 MB (Gemini's Files API max is 2 GB).
MAX_UPLOAD_MB = 100
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MB

GEMINI_POLL_TIMEOUT_SECONDS = 180
GEMINI_POLL_INTERVAL_SECONDS = 2

ALLOWED_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".avi",
    ".webm",
    ".mpeg",
    ".mpg",
    ".wmv",
    ".flv",
}
ALLOWED_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
}
ALLOWED_INSTAGRAM_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

YOUTUBE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
INSTAGRAM_PATH_PATTERN = re.compile(
    r"^/(reel|reels|p)/([A-Za-z0-9_-]+)/?$",
    re.IGNORECASE,
)

# Edit this prompt if you want to change the tone or fields of the autopsy report.
ANALYSIS_PROMPT = """
Perform a concise autopsy of this short-form video. Explain its central concept
and creative choices in plain language.

Watch the actual visuals carefully and listen to the audio. Ground every detail
in what is actually visible or audible in the clip—do not invent generic props,
lighting, dialogue, or editing advice.

Return every requested field:
- A short title, core idea, opening hook, format/style, key takeaways,
  visual and audio observations, and likely target audience.
- An honest brainrot score from 1 (calm/minimal) to 10 (peak dopamine chaos),
  based on pacing, meme density, and attention-hacking edits—do not inflate it.
- A witty one-line forensic verdict that matches the score.
- Why it works (the specific editing, pacing, or psychological hooks).
- One original remix idea adapting the format for a completely different topic.
- Concrete step-by-step recreation instructions based only on this clip.
- A shot-by-shot breakdown with MM:SS-MM:SS timestamps covering what is shown,
  what is spoken or shown as text, and the edit cue at each step.
- A fill-in-the-blank 30-45 second script template following the actual beat
  progression observed in this clip.
- Audio and caption notes covering music energy, voiceover delivery (note
  whether speech sounds live, lip-synced, or dubbed/pitch-shifted when audible),
  sound effects, and on-screen text styling (placement, color, background box
  or highlight vs. outline, exact punctuation/emojis, and whether it persists
  or disappears).

Describe posture, gestures, and camera shifts accurately with timestamps.
If the clip uses puns, malapropisms, or wordplay, explain them in
key_takeaways and why_it_works. If the clip is in Hindi, write grammatically
natural Hindi/Hinglish where appropriate.
""".strip()

GENERIC_ANALYSIS_ERROR = "The analysis service failed to process this video. Please try again."
YOUTUBE_URL_ERROR = "Enter a valid public https:// YouTube video or Shorts URL."
INSTAGRAM_URL_ERROR = (
    "Enter a valid https:// Instagram Reel or post URL, "
    "such as https://www.instagram.com/reel/..."
)

# ---------------------------------------------------------------------------
# FastAPI app & security headers
# ---------------------------------------------------------------------------

app = FastAPI(title="Brainrot Autopsy")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# ---------------------------------------------------------------------------
# Request & response schemas
# ---------------------------------------------------------------------------


class YouTubeRequest(BaseModel):
    url: str = Field(max_length=2048)


class InstagramRequest(BaseModel):
    url: str = Field(max_length=2048)


class ShotStep(BaseModel):
    timestamp: str
    visual_shot: str
    spoken_or_text: str
    editing_cue: str


class ReelConcept(BaseModel):
    title: str
    core_idea: str
    hook: str
    format_style: str
    key_takeaways: list[str]
    visual_and_audio_notes: str
    target_audience: str
    brainrot_score: int = Field(ge=1, le=10)
    brainrot_verdict: str
    why_it_works: str
    remix_idea: str
    recreate_steps: list[str]
    shot_breakdown: list[ShotStep]
    script_template: str
    audio_and_caption_style: str


# ---------------------------------------------------------------------------
# URL validation helpers
# ---------------------------------------------------------------------------


def parse_https_url(
    raw_url: str,
    allowed_hosts: set[str],
    error_message: str,
) -> ParseResult:
    """Validate that a URL uses HTTPS, has no embedded credentials/custom port, and matches allowed_hosts."""
    try:
        parsed = urlparse(raw_url.strip())
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=error_message) from exc

    if (
        parsed.scheme.lower() != "https"
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or hostname not in allowed_hosts
    ):
        raise HTTPException(status_code=400, detail=error_message)

    return parsed


def normalize_youtube_url(raw_url: str) -> str:
    """Return a clean canonical watch URL for supported YouTube links."""
    parsed = parse_https_url(raw_url, ALLOWED_YOUTUBE_HOSTS, YOUTUBE_URL_ERROR)
    hostname = (parsed.hostname or "").lower()
    video_id: str | None = None

    if hostname == "youtu.be":
        match = re.fullmatch(r"/([A-Za-z0-9_-]+)/?", parsed.path)
        video_id = match.group(1) if match else None
    elif match := re.fullmatch(r"/shorts/([A-Za-z0-9_-]+)/?", parsed.path, re.IGNORECASE):
        video_id = match.group(1)
    elif parsed.path == "/watch":
        v_values = parse_qs(parsed.query).get("v")
        if v_values and YOUTUBE_ID_PATTERN.fullmatch(v_values[0]):
            video_id = v_values[0]

    if not video_id:
        raise HTTPException(status_code=400, detail=YOUTUBE_URL_ERROR)

    return f"https://www.youtube.com/watch?v={quote(video_id, safe='')}"


def normalize_instagram_url(raw_url: str) -> str:
    """Return a clean canonical Instagram Reel/post URL without tracking query params."""
    parsed = parse_https_url(raw_url, ALLOWED_INSTAGRAM_HOSTS, INSTAGRAM_URL_ERROR)
    match = INSTAGRAM_PATH_PATTERN.fullmatch(parsed.path)
    if not match:
        raise HTTPException(status_code=400, detail=INSTAGRAM_URL_ERROR)

    kind, shortcode = match.group(1).lower(), match.group(2)
    return f"https://www.instagram.com/{kind}/{shortcode}/"


# ---------------------------------------------------------------------------
# File & yt-dlp helpers
# ---------------------------------------------------------------------------


def save_upload_to_temp_file(upload: UploadFile, suffix: str) -> Path:
    """Stream an uploaded file to disk in chunks so oversized requests cannot fill storage."""
    tmp_path: Path | None = None
    bytes_written = 0

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp_file:
            tmp_path = Path(tmp_file.name)
            while chunk := upload.file.read(UPLOAD_CHUNK_SIZE):
                bytes_written += len(chunk)
                if bytes_written > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Video exceeds the {MAX_UPLOAD_MB} MB upload limit.",
                    )
                tmp_file.write(chunk)

        if bytes_written == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")

        return tmp_path
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def build_ytdlp_options(output_dir: Path) -> dict:
    """Configure yt-dlp with safe extractor, timeout, and size limits."""
    options = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        # Disable fallback to the generic extractor for tighter URL scoping.
        "allowed_extractors": ["default", "-generic"],
        "max_filesize": MAX_UPLOAD_BYTES,
        "socket_timeout": 15,
        "retries": 2,
        "restrictfilenames": True,
        "quiet": True,
        "no_warnings": True,
    }

    if shutil.which("ffmpeg"):
        options["format"] = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"
        options["merge_output_format"] = "mp4"
    else:
        options["format"] = "b[ext=mp4]/b"

    return options


def find_downloaded_video(download_dir: Path, info: dict | None) -> Path | None:
    """Locate the downloaded video inside download_dir and confirm its extension is allowed."""
    resolved_dir = download_dir.resolve()

    if info:
        requested_downloads = info.get("requested_downloads") or []
        filepath = requested_downloads[0].get("filepath") if requested_downloads else None
        if filepath:
            candidate = Path(filepath).resolve()
            if (
                candidate.is_file()
                and candidate.is_relative_to(resolved_dir)
                and candidate.suffix.lower() in ALLOWED_EXTENSIONS
            ):
                return candidate

    for path in download_dir.iterdir():
        if path.is_file() and path.suffix.lower() in ALLOWED_EXTENSIONS:
            return path

    return None


# ---------------------------------------------------------------------------
# Gemini analysis helpers
# ---------------------------------------------------------------------------


def get_gemini_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Gemini API key is missing. Set GEMINI_API_KEY or GOOGLE_API_KEY in your .env file.",
        )

    try:
        return genai.Client(api_key=api_key)
    except APIError as exc:
        logger.exception("Gemini client initialization failed")
        raise HTTPException(status_code=502, detail=GENERIC_ANALYSIS_ERROR) from exc


def wait_for_gemini_file(client: genai.Client, uploaded_file):
    """Poll Gemini's Files API until the uploaded video finishes processing."""
    deadline = time.monotonic() + GEMINI_POLL_TIMEOUT_SECONDS
    current_file = uploaded_file

    while not current_file.state or current_file.state.name == "PROCESSING":
        if time.monotonic() >= deadline:
            raise HTTPException(
                status_code=502,
                detail="Timed out while processing the uploaded video.",
            )
        time.sleep(GEMINI_POLL_INTERVAL_SECONDS)
        current_file = client.files.get(name=current_file.name)

    if current_file.state and current_file.state.name == "FAILED":
        raise HTTPException(
            status_code=502,
            detail="Gemini could not process this video file.",
        )

    return current_file


def run_video_analysis(client: genai.Client, video_part: dict[str, str]) -> ReelConcept:
    """Send a video input to Gemini and validate the structured JSON response."""
    interaction = client.interactions.create(
        model=MODEL_ID,
        input=[video_part, {"type": "text", "text": ANALYSIS_PROMPT}],
        # Requests are single-turn, so opt out of server-side interaction storage.
        store=False,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": ReelConcept.model_json_schema(),
        },
    )
    return ReelConcept.model_validate_json(interaction.output_text)


def analyze_local_video_file(client: genai.Client, video_path: Path) -> ReelConcept:
    """Upload a local video to Gemini, run the autopsy, and delete the remote copy."""
    remote_file = None
    try:
        remote_file = client.files.upload(file=str(video_path))
        ready_file = wait_for_gemini_file(client, remote_file)
        return run_video_analysis(
            client,
            {
                "type": "video",
                "uri": ready_file.uri,
                "mime_type": ready_file.mime_type,
            },
        )
    except (APIError, ValidationError) as exc:
        logger.exception("Gemini local-video analysis failed")
        raise HTTPException(status_code=502, detail=GENERIC_ANALYSIS_ERROR) from exc
    finally:
        if remote_file is not None:
            try:
                client.files.delete(name=remote_file.name)
            except APIError:
                logger.exception("Could not delete temporary Gemini file: %s", remote_file.name)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(INDEX_HTML_PATH)


@app.post("/analyze-upload", response_model=ReelConcept)
def analyze_upload(file: UploadFile = File(...)) -> ReelConcept:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        allowed_list = ", ".join(ext.lstrip(".").upper() for ext in sorted(ALLOWED_EXTENSIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported video format. Upload one of: {allowed_list}.",
        )

    client = get_gemini_client()
    tmp_path = save_upload_to_temp_file(file, suffix)
    try:
        return analyze_local_video_file(client, tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not delete temporary upload: %s", tmp_path)


@app.post("/analyze-youtube", response_model=ReelConcept)
def analyze_youtube(request: YouTubeRequest) -> ReelConcept:
    canonical_url = normalize_youtube_url(request.url)
    client = get_gemini_client()

    try:
        return run_video_analysis(client, {"type": "video", "uri": canonical_url})
    except (APIError, ValidationError) as exc:
        logger.exception("Gemini YouTube analysis failed")
        raise HTTPException(status_code=502, detail=GENERIC_ANALYSIS_ERROR) from exc


@app.post("/analyze-instagram-url", response_model=ReelConcept)
def analyze_instagram_url(request: InstagramRequest) -> ReelConcept:
    canonical_url = normalize_instagram_url(request.url)
    client = get_gemini_client()

    with tempfile.TemporaryDirectory() as tmp_dir:
        ydl_opts = build_ytdlp_options(Path(tmp_dir))
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(canonical_url, download=True)
        except DownloadError as exc:
            logger.warning("Instagram download failed: %s", exc)
            raise HTTPException(
                status_code=502,
                detail=(
                    "Instagram could not provide this video. The Reel may be private, "
                    "login-walled, deleted, or blocked. Try the Upload Specimen tab instead."
                ),
            ) from exc

        video_path = find_downloaded_video(Path(tmp_dir), info)
        if video_path is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"This Instagram link did not yield a supported video under {MAX_UPLOAD_MB} MB "
                    "(photo posts and carousels are not supported)."
                ),
            )

        # Double-check size on disk in case the server omitted Content-Length.
        if video_path.stat().st_size > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"This video exceeds the {MAX_UPLOAD_MB} MB size limit.",
            )

        return analyze_local_video_file(client, video_path)