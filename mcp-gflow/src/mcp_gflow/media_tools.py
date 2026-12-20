"""Local media helpers: image encoding, C2PA-preserving file naming, and ffmpeg QA frames."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
from pathlib import Path
import shutil
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse
import weakref

_FFMPEG_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_MAX_CONCURRENT_FFMPEG = 6


def _ffmpeg_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _FFMPEG_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_FFMPEG)
        _FFMPEG_SEMAPHORES[loop] = sem
    return sem


async def _run_subprocess(
    *args: str,
    timeout_seconds: float,
    label: str,
) -> Tuple[int, bytes, bytes]:
    """Execute a subprocess with ``stdin=DEVNULL`` (safe under MCP stdio) and bounded timeout."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        return int(proc.returncode or 0), stdout, stderr
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise RuntimeError(f"{label} timed out after {timeout_seconds:.0f}s") from exc
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
        raise


_MIME_BY_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"RIFF", "image/webp"),
)


def detect_image_mime(raw: bytes, path: Path) -> str:
    """Detect image MIME type from magic bytes or extension."""
    for prefix, mime in _MIME_BY_MAGIC:
        if raw.startswith(prefix):
            if prefix == b"RIFF" and b"WEBP" not in raw[:16]:
                continue
            return mime
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/png"


def encode_image_data_uri(path: str | Path, max_bytes: int = 20 * 1024 * 1024) -> str:
    """Validate a local image path and return an OpenAI ``data:image/...;base64,...`` URI."""
    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise FileNotFoundError(f"Reference image not found: {file_path}")
    raw = file_path.read_bytes()
    if not raw:
        raise ValueError(f"Reference image is empty: {file_path}")
    if len(raw) > max_bytes:
        raise ValueError(
            f"Reference image exceeds {max_bytes // (1024 * 1024)} MiB limit: {file_path}"
        )
    mime = detect_image_mime(raw, file_path)
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file on disk."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_flow_image_aspect(aspect_ratio: Optional[str]) -> str:
    """Map aspect ratio text to Google Flow's canonical image aspect string."""
    raw = str(aspect_ratio or "9:16").strip().lower()
    mapping = {
        "9:16": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "portrait": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "16:9": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "landscape": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "1:1": "IMAGE_ASPECT_RATIO_SQUARE",
        "square": "IMAGE_ASPECT_RATIO_SQUARE",
        "4:3": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "3:4": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "3:2": "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO",
        "2:3": "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE",
        "4:5": "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE",
        "5:4": "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR",
        "21:9": "IMAGE_ASPECT_RATIO_ULTRAWIDE",
        "ultrawide": "IMAGE_ASPECT_RATIO_ULTRAWIDE",
        "4:1": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE",
        "1:4": "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR",
        "8:1": "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE",
        "1:8": "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT",
    }
    return mapping.get(raw, "IMAGE_ASPECT_RATIO_PORTRAIT")


def resolve_download_target(
    *,
    output_dir: Path,
    default_stem: str,
    url: str,
    content_type: str = "",
    save_path: Optional[str] = None,
    fallback_ext: str = ".bin",
) -> Path:
    """Resolve destination path preserving original extension without re-encoding."""
    if save_path:
        target = Path(save_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    ext = ""
    parsed_path = urlparse(url).path
    if "." in Path(parsed_path).name:
        ext = Path(parsed_path).suffix.lower()
    if not ext and content_type:
        ct = content_type.split(";")[0].strip().lower()
        ext = {
            "video/mp4": ".mp4",
            "video/webm": ".webm",
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
        }.get(ct, "")
    if not ext:
        ext = fallback_ext
    output_dir.mkdir(parents=True, exist_ok=True)
    return (output_dir / f"{default_stem}{ext}").resolve()


def ffmpeg_binaries() -> Dict[str, Optional[str]]:
    """Return paths to ffmpeg and ffprobe if installed on PATH."""
    return {
        "ffmpeg": shutil.which("ffmpeg"),
        "ffprobe": shutil.which("ffprobe"),
    }


async def probe_video(video_path: str | Path) -> Dict[str, Any]:
    """Run ffprobe on a local video file and return basic stream/format metadata."""
    bins = ffmpeg_binaries()
    if not bins["ffprobe"]:
        raise RuntimeError("ffprobe is not installed or not on PATH")
    target = Path(video_path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"Video file not found: {target}")

    returncode, stdout, stderr = await _run_subprocess(
        bins["ffprobe"],
        "-v",
        "error",
        "-show_entries",
        "format=duration,size:stream=codec_name,width,height,r_frame_rate,codec_type",
        "-of",
        "json",
        str(target),
        timeout_seconds=30.0,
        label="ffprobe",
    )
    if returncode != 0:
        raise RuntimeError(
            f"ffprobe failed ({returncode}): {stderr.decode('utf-8', errors='replace').strip()}"
        )
    parsed = json.loads(stdout.decode("utf-8"))
    fmt = parsed.get("format") or {}
    streams = parsed.get("streams") or []
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "path": str(target),
        "duration_seconds": float(fmt.get("duration") or 0.0),
        "size_bytes": int(fmt.get("size") or target.stat().st_size),
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "codec": video_stream.get("codec_name"),
        "frame_rate": video_stream.get("r_frame_rate"),
        "has_audio": audio_stream is not None,
    }


async def extract_qa_frames(
    video_path: str | Path,
    *,
    timestamps: Optional[Iterable[float]] = None,
    output_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Extract still PNG frames at requested timestamps for visual QA."""
    bins = ffmpeg_binaries()
    if not bins["ffmpeg"] or not bins["ffprobe"]:
        raise RuntimeError("Both ffmpeg and ffprobe must be installed on PATH")

    target = Path(video_path).expanduser().resolve()
    info = await probe_video(target)
    duration = float(info["duration_seconds"] or 0.0)

    requested = list(timestamps) if timestamps is not None else [0.0, 2.0, 4.0, 5.0, 6.0, 8.0, 10.0]
    valid_times: List[float] = []
    for ts in requested:
        val = float(ts)
        if val < 0:
            continue
        if duration > 0 and val > max(0.0, duration - 0.05):
            continue
        if val not in valid_times:
            valid_times.append(val)
    if duration > 0.25:
        tail = round(max(0.0, duration - 0.1), 2)
        if tail not in valid_times:
            valid_times.append(tail)
    if not valid_times:
        valid_times = [0.0]

    frames_dir = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else (target.parent / f"{target.stem}_qa_frames").resolve()
    )
    frames_dir.mkdir(parents=True, exist_ok=True)

    sem = _ffmpeg_semaphore()

    async def _extract_one(ts: float) -> Dict[str, Any]:
        label = f"{ts:.2f}".rstrip("0").rstrip(".") or "0"
        out_png = frames_dir / f"frame_{label.replace('.', '_')}s.png"
        async with sem:
            returncode, _, stderr = await _run_subprocess(
                bins["ffmpeg"],
                "-nostdin",
                "-y",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(target),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(out_png),
                timeout_seconds=60.0,
                label=f"ffmpeg (t={ts}s)",
            )
        if returncode != 0 or not out_png.is_file():
            raise RuntimeError(
                f"ffmpeg failed at t={ts}s: {stderr.decode('utf-8', errors='replace').strip()}"
            )
        return {"timestamp_seconds": ts, "path": str(out_png)}

    extracted = list(await asyncio.gather(*(_extract_one(ts) for ts in valid_times)))

    return {
        "video": info,
        "frames_dir": str(frames_dir),
        "frames": extracted,
    }
