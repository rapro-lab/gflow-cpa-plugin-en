"""Plugin-layer extensions for Google Flow 2026-12 models, modes, and diagnostics.

All upstream files under ``python/flow2api`` remain hash-pinned; this module
registers Omni 1.2 Flash (3-15s, 360p/720p), explicit frames vs. elements
routing, mediaId reuse, resolution enum alignment, and granular
``PUBLIC_ERROR_*`` safety diagnostics through plugin mixins and adapters.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import asyncio
import base64
import hashlib
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


CURRENT_REQUEST_OPTIONS: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "gflow_request_options", default=None
)

OMNI_12_MIN_DURATION = 3
OMNI_12_MAX_DURATION = 15
OMNI_12_MAX_FRAMES_START_END_DURATION = 10
OMNI_12_MAX_REFERENCES = 10
IMAGE_MAX_REFERENCES = 10
IMAGE_MAX_BATCH_COUNT = 4

BELUGA_THINKING_MODELS = frozenset({"BELUGA", "BELUGA_THINKING_MED"})

BELUGA_THINKING_PROTO_MAP: Dict[str, int] = {
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
}

IMAGE_NATIVE_RES_PROTO_MAP: Dict[str, int] = {
    "1k": 1,
    "2k": 2,
}

# Verified against Flow's live JS (_.ou, _.kPb, LAa) and HTrJv MODEL_CONFIG.
# Tuple: (human_aspect, model_slug, flow_enum_name, proto_int, float_ratio)
IMAGE_ASPECT_SPECS: List[Tuple[str, str, str, int, float]] = [
    ("1:1", "square", "IMAGE_ASPECT_RATIO_SQUARE", 1, 1.0),
    ("9:16", "portrait", "IMAGE_ASPECT_RATIO_PORTRAIT", 2, 9 / 16),
    ("16:9", "landscape", "IMAGE_ASPECT_RATIO_LANDSCAPE", 3, 16 / 9),
    ("3:4", "three-four", "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR", 4, 3 / 4),
    ("4:3", "four-three", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE", 5, 4 / 3),
    ("2:3", "two-three", "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE", 6, 2 / 3),
    ("3:2", "three-two", "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO", 7, 3 / 2),
    ("4:5", "four-five", "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE", 8, 4 / 5),
    ("5:4", "five-four", "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR", 9, 5 / 4),
    ("21:9", "ultrawide", "IMAGE_ASPECT_RATIO_ULTRAWIDE", 10, 21 / 9),
    ("1:4", "one-four", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR", 11, 1 / 4),
    ("4:1", "four-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE", 12, 4.0),
    ("1:8", "one-eight", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT", 13, 1 / 8),
    ("8:1", "eight-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE", 14, 8.0),
]

CLASSIC_IMAGE_ASPECTS: List[str] = ["1:1", "16:9", "9:16", "4:3", "3:4"]
ALL_IMAGE_ASPECTS: List[str] = [spec[0] for spec in IMAGE_ASPECT_SPECS]
ALL_IMAGE_SLUGS: List[str] = [spec[1] for spec in IMAGE_ASPECT_SPECS]

IMAGE_SLUG_TO_FLOW_ENUM: Dict[str, str] = {spec[1]: spec[2] for spec in IMAGE_ASPECT_SPECS}
IMAGE_SLUG_TO_FLOAT: Dict[str, float] = {spec[1]: spec[4] for spec in IMAGE_ASPECT_SPECS}

IMAGE_ASPECT_TO_SLUG: Dict[str, str] = {}
for _human, _slug, _flow_enum, _proto, _ratio in IMAGE_ASPECT_SPECS:
    IMAGE_ASPECT_TO_SLUG[_human] = _slug
    IMAGE_ASPECT_TO_SLUG[_human.replace(":", "-")] = _slug
    IMAGE_ASPECT_TO_SLUG[_slug] = _slug
    IMAGE_ASPECT_TO_SLUG[_slug.replace("-", "_")] = _slug
    IMAGE_ASPECT_TO_SLUG[_flow_enum.lower()] = _slug
IMAGE_ASPECT_TO_SLUG["image_aspect_ratio_16_9"] = "landscape"
IMAGE_ASPECT_TO_SLUG["image_aspect_ratio_four_three"] = "four-three"
IMAGE_ASPECT_TO_SLUG["image_aspect_ratio_three_four"] = "three-four"

FRONTEND_IMAGE_ASPECT_PROTO_MAP: Dict[str, int] = {
    spec[2]: spec[3] for spec in IMAGE_ASPECT_SPECS
}
FRONTEND_IMAGE_ASPECT_PROTO_MAP.update({
    "IMAGE_ASPECT_RATIO_16_9": 3,
    "IMAGE_ASPECT_RATIO_FOUR_THREE": 5,
    "IMAGE_ASPECT_RATIO_THREE_FOUR": 4,
    "LANDSCAPE": 3,
    "PORTRAIT": 2,
    "SQUARE": 1,
    "ULTRAWIDE": 10,
})

_SENTINEL_PREFIX = b"__GFLOW_MEDIA_ID__:"
_UPSAMPLED_RECORD_RE = re.compile(r"_(?:[a-z0-9]+_)?upsampled$", re.IGNORECASE)
_PUBLIC_ERROR_RE = re.compile(r"PUBLIC_ERROR_[A-Z0-9_]+")

PROBABILISTIC_OUTPUT_SAFETY_CODES = frozenset({
    "PUBLIC_ERROR_UNSAFE_GENERATION",
    "PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED",
    "PUBLIC_ERROR_VERTEX_SAFETY_FILTER_TRIGGERED",
})

PUBLIC_ERROR_DETAILS: Dict[str, Tuple[str, str, int]] = {
    "PUBLIC_ERROR_SEXUAL_UPLOAD": (
        "gflow_safety_sexual_upload",
        "Reference image rejected at upload by sexual content policy; change garment/image rather than retrying",
        400,
    ),
    "PUBLIC_ERROR_UNSAFE_IMAGE_UPLOAD": (
        "gflow_safety_upload",
        "Reference image rejected at upload by content safety filter",
        400,
    ),
    "PUBLIC_ERROR_MINOR_UPLOAD": (
        "gflow_safety_minor",
        "Reference image rejected at upload by minor safety policy",
        400,
    ),
    "PUBLIC_ERROR_MINOR_HARM_UPLOAD": (
        "gflow_safety_minor",
        "Reference image rejected at upload by minor safety policy",
        400,
    ),
    "PUBLIC_ERROR_PHOTOREAL_UPLOAD": (
        "gflow_safety_photoreal_upload",
        "Reference image rejected at upload by photorealistic person policy",
        400,
    ),
    "PUBLIC_ERROR_PROMINENT_PEOPLE_UPLOAD": (
        "gflow_safety_prominent_people",
        "Reference image rejected at upload by prominent people policy",
        400,
    ),
    "PUBLIC_ERROR_PHOTOREAL_INPUT_IMAGE": (
        "gflow_safety_photoreal_input",
        "Reference image blocked by photorealistic person policy",
        400,
    ),
    "PUBLIC_ERROR_PROMINENT_PEOPLE_INPUT_IMAGE": (
        "gflow_safety_prominent_people",
        "Reference image blocked by prominent people policy",
        400,
    ),
    "PUBLIC_ERROR_MINOR_INPUT_IMAGE": (
        "gflow_safety_minor",
        "Reference image blocked by minor safety policy",
        400,
    ),
    "PUBLIC_ERROR_IP_INPUT_IMAGE": (
        "gflow_safety_ip_input",
        "Reference image blocked by intellectual property policy",
        400,
    ),
    "PUBLIC_ERROR_SEXUAL": (
        "gflow_safety_sexual",
        "Generation blocked by sexual content policy; adjust garment or framing rather than bypassing",
        422,
    ),
    "PUBLIC_ERROR_MINOR": (
        "gflow_safety_minor",
        "Generation blocked by minor safety policy",
        422,
    ),
    "PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED": (
        "gflow_safety_prominent_people",
        "Prompt or reference media triggered the prominent people / face safety filter",
        422,
    ),
    "PUBLIC_ERROR_UNSAFE_GENERATION": (
        "gflow_safety_output",
        "Prompt or reference media triggered the content safety filter",
        422,
    ),
    "PUBLIC_ERROR_VERTEX_SAFETY_FILTER_TRIGGERED": (
        "gflow_safety_output",
        "Generation triggered the Vertex output safety filter",
        422,
    ),
    "PUBLIC_ERROR_DANGER_FILTER": (
        "gflow_safety_danger",
        "Generation blocked by dangerous content filter",
        422,
    ),
    "PUBLIC_ERROR_VIOLENCE_FILTER": (
        "gflow_safety_violence",
        "Generation blocked by violence content filter",
        422,
    ),
    "PUBLIC_ERROR_REPUTATIONAL": (
        "gflow_safety_reputational",
        "Generation blocked by reputational safety filter",
        422,
    ),
    "PUBLIC_ERROR_AUDIO_FILTERED": (
        "gflow_safety_audio",
        "Generated audio triggered the audio safety filter",
        422,
    ),
    "PUBLIC_ERROR_NON_ENGLISH_PROMPT": (
        "gflow_non_english_prompt",
        "Flow rejected a non-English prompt for this model; translate the prompt to English",
        400,
    ),
    "PUBLIC_ERROR_MODEL_ACCESS_DENIED": (
        "gflow_model_access_denied",
        "This account tier does not have access to the requested model or duration",
        403,
    ),
    "PUBLIC_ERROR_USER_QUOTA_REACHED": (
        "gflow_quota_reached",
        "Google Flow account credits or quota exhausted",
        429,
    ),
    "PUBLIC_ERROR_CONCURRENT_LIMIT_REACHED": (
        "gflow_concurrent_limit",
        "Google Flow account concurrent generation limit reached",
        429,
    ),
}


def make_media_id_sentinel(media_id: str) -> bytes:
    """Create deterministic placeholder bytes mapped to an existing Flow mediaId."""
    return _SENTINEL_PREFIX + media_id.strip().encode("utf-8")


def _read_nested(params: Dict[str, Any], *keys: str) -> Any:
    if not isinstance(params, dict):
        return None
    extra = params.get("extra_body") or params.get("extraBody") or {}
    gen = params.get("generationConfig") or params.get("generation_config") or {}
    vid = (
        (gen.get("videoConfig") or gen.get("video_config") or {})
        if isinstance(gen, dict)
        else {}
    )
    for source in (params, vid, gen, extra):
        if isinstance(source, dict):
            for key in keys:
                if key in source and source[key] is not None:
                    return source[key]
    return None


def normalize_video_mode(value: Any) -> Optional[str]:
    """Normalize explicit video mode into ``frames``, ``elements``, ``text``, or ``extend``."""
    if not isinstance(value, str):
        return None
    raw = value.strip().lower().replace("-", "_")
    if not raw:
        return None
    if raw in {"frame", "frames", "i2v", "start_frame", "start_end", "start_end_frames", "interpolation"}:
        return "frames"
    if raw in {"element", "elements", "ingredient", "ingredients", "reference", "references", "r2v"}:
        return "elements"
    if raw in {"text", "t2v"}:
        return "text"
    if raw in {"extend", "continue"}:
        return "extend"
    raise ValueError(
        f"Unsupported video_mode '{value}'; expected 'frames', 'elements', 'text', or 'extend'"
    )


def normalize_video_resolution(value: Any, model: str = "") -> Optional[str]:
    """Normalize explicit video resolution to ``360p`` or ``720p``."""
    if isinstance(value, str) and value.strip():
        raw = value.strip().lower()
        if "360" in raw or raw == "low":
            return "360p"
        if "720" in raw or raw in {"hd", "standard", "medium"}:
            return "720p"
        if "1080" in raw:
            return "1080p"
        if "4k" in raw:
            return "4k"
    model_low = str(model or "").lower()
    if "-360p" in model_low or "_360p" in model_low:
        return "360p"
    return None


def normalize_image_count(value: Any) -> int:
    """Normalize requested batch image count (1..4) for a single Flow image generation call."""
    if value is None or value == "":
        return 1
    if isinstance(value, bool):
        raise ValueError("Image count must be an integer between 1 and 4")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported image count '{value}'; expected an integer between 1 and 4") from exc
    if parsed < 1 or parsed > IMAGE_MAX_BATCH_COUNT:
        raise ValueError(
            f"Unsupported image count '{value}'; Flow supports 1 to {IMAGE_MAX_BATCH_COUNT} images per request"
        )
    return parsed


def normalize_thinking_level(value: Any) -> Optional[str]:
    """Normalize Nano Banana 2.1 / 3 reasoning level into ``minimal``, ``low``, ``medium``, ``high``, or ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"Unsupported thinking_level '{value}'; expected 'minimal', 'low', 'medium', or 'high'"
        )
    raw = value.strip().lower().replace("-", "_").replace(" ", "_")
    if not raw or raw in {"default", "none", "off", "auto"}:
        return None
    if raw in {"minimal", "min"}:
        return "minimal"
    if raw in {"low", "baixo"}:
        return "low"
    if raw in {"medium", "med", "medio", "médio"}:
        return "medium"
    if raw in {"high", "alto", "max"}:
        return "high"
    raise ValueError(
        f"Unsupported thinking_level '{value}'; expected 'minimal', 'low', 'medium', or 'high'"
    )


def _clean_id_list(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]


def extract_request_options(params: Dict[str, Any]) -> Dict[str, Any]:
    """Extract plugin-level Flow options from a chat completion request."""
    model = str(params.get("model") or "")
    video_mode = normalize_video_mode(
        _read_nested(params, "video_mode", "videoMode", "gflow_video_mode", "mode")
    )
    resolution = normalize_video_resolution(
        _read_nested(params, "resolution", "video_resolution", "videoResolution"),
        model=model,
    )
    start_media_id = _read_nested(params, "start_media_id", "startMediaId")
    end_media_id = _read_nested(params, "end_media_id", "endMediaId")
    start_media_id = str(start_media_id).strip() if isinstance(start_media_id, str) and start_media_id.strip() else None
    end_media_id = str(end_media_id).strip() if isinstance(end_media_id, str) and end_media_id.strip() else None

    media_ids = _clean_id_list(
        _read_nested(params, "media_ids", "mediaIds", "reference_media_ids", "referenceMediaIds", "element_media_ids")
    )
    if (start_media_id or end_media_id) and video_mode is None:
        video_mode = "frames"
    elif media_ids and video_mode is None:
        video_mode = "elements"
    thinking_level = normalize_thinking_level(
        _read_nested(
            params,
            "thinking_level",
            "thinkingLevel",
            "reasoning_level",
            "reasoningLevel",
            "reasoning_effort",
            "reasoningEffort",
        )
    )
    count = normalize_image_count(
        _read_nested(
            params,
            "count",
            "n",
            "image_count",
            "imageCount",
            "output_count",
            "outputCount",
        )
    )

    return {
        "video_mode": video_mode,
        "resolution": resolution,
        "thinking_level": thinking_level,
        "count": count,
        "start_media_id": start_media_id,
        "end_media_id": end_media_id,
        "media_ids": media_ids,
        "upload_cache": {},
        "uploaded_media": [],
        "generated_media": [],
        "last_media": None,
        "effective_video_mode": None,
        "active_image_resolution": None,
    }


@contextmanager
def request_options_scope(params: Optional[Dict[str, Any]] = None):
    """Bind request-scoped options (video_mode, resolution, upload cache) cleanly."""
    opts = extract_request_options(params or {})
    token = CURRENT_REQUEST_OPTIONS.set(opts)
    try:
        yield opts
    finally:
        CURRENT_REQUEST_OPTIONS.reset(token)


def register_modern_models(model_config: Dict[str, Dict[str, Any]]) -> None:
    """Register Nano Banana 3, extended image aspects, Omni 1.2 Flash, and align limits."""
    # Update image models to allow up to 10 reference images (matching live HTrJv).
    for cfg in model_config.values():
        if cfg.get("type") == "image" and cfg.get("supports_images"):
            if (cfg.get("max_images") or 0) < IMAGE_MAX_REFERENCES:
                cfg["max_images"] = IMAGE_MAX_REFERENCES

    # Register all 14 aspect ratios for Nano Banana 2.1 (BELUGA) and Nano Banana 3 (BELUGA_THINKING_MED).
    for slug, flow_enum in IMAGE_SLUG_TO_FLOW_ENUM.items():
        # Nano Banana 2.1 (BELUGA) extended ratios (classic 5 already exist from upstream)
        for size_suffix, upsample_res in (
            ("", None),
            ("-2k", "UPSAMPLE_IMAGE_RESOLUTION_2K"),
            ("-4k", "UPSAMPLE_IMAGE_RESOLUTION_4K"),
        ):
            beluga_key = f"gemini-3.1-flash-image-{slug}{size_suffix}"
            if beluga_key not in model_config:
                entry = {
                    "type": "image",
                    "model_name": "BELUGA",
                    "aspect_ratio": flow_enum,
                    "supports_images": True,
                    "min_images": 0,
                    "max_images": IMAGE_MAX_REFERENCES,
                    "listed": True,
                    "display_name": "Nano Banana 2.1",
                }
                if upsample_res:
                    entry["upsample"] = upsample_res
                model_config[beluga_key] = entry

        # Nano Banana 3 (BELUGA_THINKING_MED): native 1k/2k in ogiZ0b (request[17]), 4k via upsample.
        for size_suffix, native_res, upsample_res in (
            ("", "1k", None),
            ("-2k", "2k", None),
            ("-4k", "2k", "UPSAMPLE_IMAGE_RESOLUTION_4K"),
        ):
            nb3_key = f"nano-banana-3-{slug}{size_suffix}"
            entry = {
                "type": "image",
                "model_name": "BELUGA_THINKING_MED",
                "aspect_ratio": flow_enum,
                "native_image_resolution": native_res,
                "supports_images": True,
                "min_images": 0,
                "max_images": IMAGE_MAX_REFERENCES,
                "listed": True,
                "display_name": "Nano Banana 3",
            }
            if upsample_res:
                entry["upsample"] = upsample_res
            model_config[nb3_key] = entry

    # Enrich Veo 3.1 Lite configs with explicit start/end/reference keys.
    for orientation in ("landscape", "portrait"):
        lite_8s = model_config.get(f"veo_3_1_t2v_lite_{orientation}")
        if lite_8s is not None:
            lite_8s.update({
                "start_frame_model_key": "veo_3_1_i2v_lite",
                "start_end_model_key": "veo_3_1_interpolation_lite",
                "reference_model_key": "veo_3_1_r2v_lite",
                "max_images": 3,
                "supports_images": True,
            })
        lite_r2v = model_config.get(f"veo-3.1-lite-r2v-8s-{orientation}") or model_config.get(f"veo_3_1_r2v_lite_{orientation}")
        if lite_r2v is not None:
            lite_r2v.update({
                "start_frame_model_key": "veo_3_1_i2v_lite",
                "start_end_model_key": "veo_3_1_interpolation_lite",
                "reference_model_key": "veo_3_1_r2v_lite",
            })
        for s in (4, 6):
            for key_name in (f"veo-3.1-lite-{s}s-{orientation}", f"veo_3_1_t2v_lite_{s}s_{orientation}"):
                entry = model_config.get(key_name)
                if entry is not None:
                    entry.update({
                        "start_frame_model_key": f"veo_3_1_i2v_s_lite_{s}s",
                        "start_end_model_key": f"veo_3_1_i2v_s_lite_{s}s_fl",
                        "supports_images": True,
                        "max_images": 2,
                    })

    # Register Omni 1.2 Flash (macaron_cookie) for 3..15s across 720p and 360p.
    for orientation, ratio in (
        ("landscape", "VIDEO_ASPECT_RATIO_LANDSCAPE"),
        ("portrait", "VIDEO_ASPECT_RATIO_PORTRAIT"),
    ):
        for res_suffix, key_suffix, res_enum in (
            ("", "", None),
            ("-360p", "_360p", "VIDEO_RESOLUTION_360P"),
        ):
            for seconds in range(OMNI_12_MIN_DURATION, OMNI_12_MAX_DURATION + 1):
                entry = {
                    "type": "video",
                    "video_type": "omni",
                    "model_family": "omni-1.2-flash",
                    "duration": seconds,
                    "resolution": res_enum,
                    "model_key": f"macaron_cookie_t2v_{seconds}s{key_suffix}",
                    "reference_model_key": f"macaron_cookie_r2v_{seconds}s{key_suffix}",
                    "start_frame_model_key": f"macaron_cookie_i2v_{seconds}s{key_suffix}",
                    "start_end_model_key": (
                        f"macaron_cookie_i2v_fl_{seconds}s{key_suffix}"
                        if seconds <= OMNI_12_MAX_FRAMES_START_END_DURATION
                        else None
                    ),
                    "extend_model_key": (
                        f"macaron_cookie_extend_{seconds}s{key_suffix}"
                        if seconds <= OMNI_12_MAX_FRAMES_START_END_DURATION
                        else None
                    ),
                    "aspect_ratio": ratio,
                    "supports_images": True,
                    "min_images": 0,
                    "max_images": OMNI_12_MAX_REFERENCES,
                    "use_v2_model_config": True,
                    "allow_tier_upgrade": False,
                    "reference_duration": seconds,
                    "reference_model_display_name": "Omni 1.2 Flash",
                }
                model_config[f"omni-1.2-flash-{seconds}s-{orientation}{res_suffix}"] = entry

    model_config["omni-1.2-flash"] = dict(model_config["omni-1.2-flash-8s-landscape"])
    model_config["omni-1.2-flash-360p"] = dict(model_config["omni-1.2-flash-8s-landscape-360p"])


def classify_public_error(code: str, fallback_message: str = "") -> Tuple[str, str, int]:
    """Return ``(normalized_code, human_message, http_status)`` for a Flow PUBLIC_ERROR."""
    clean = str(code or "").strip()
    if clean in PUBLIC_ERROR_DETAILS:
        return PUBLIC_ERROR_DETAILS[clean]
    if clean.endswith("_UPLOAD"):
        return ("gflow_safety_upload", f"Reference media rejected at upload ({clean})", 400)
    return ("gflow_upstream_rejected", fallback_message or f"Flow upstream rejected request: {clean}", 422)


def _resolution_proto_value(resolution_enum: Optional[int]) -> Optional[List[int]]:
    """Map Flow resolution enum to the ``WN`` proto message (`[4]` for 360p, None for 720p)."""
    if resolution_enum in (2, 3, 4):
        return [resolution_enum]
    return None


def _summarize_payload_shape(value: Any, depth: int = 0) -> Any:
    """Return a bounded, secret-free structural summary of an RPC payload."""
    if depth >= 4:
        return f"<{type(value).__name__}>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 80 or "http" in value.lower() or "cookie" in value.lower():
            return f"<str:{len(value)}>"
        return value
    if isinstance(value, list):
        items = [_summarize_payload_shape(item, depth + 1) for item in value[:6]]
        if len(value) > 6:
            items.append(f"...(+{len(value) - 6})")
        return items
    if isinstance(value, dict):
        summary = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 6:
                summary["..."] = f"+{len(value) - 6}"
                break
            summary[str(k)] = _summarize_payload_shape(v, depth + 1)
        return summary
    return f"<{type(value).__name__}>"


def _find_public_error_code(value: Any) -> str:
    """Extract the first PUBLIC_ERROR_* code from an arbitrary nested payload."""
    if isinstance(value, str):
        match = _PUBLIC_ERROR_RE.search(value)
        return match.group(0) if match else ""
    if isinstance(value, list):
        for item in value:
            found = _find_public_error_code(item)
            if found:
                return found
    elif isinstance(value, dict):
        for item in value.values():
            found = _find_public_error_code(item)
            if found:
                return found
    return ""


class Flow2026ClientMixin:
    """Mixin over ``FlowClient`` aligning resolution enums, upload cache, and error codes."""

    CURRENT_IMAGE_MODELS = frozenset({"BELUGA", "BELUGA_THINKING_MED", "HARBOR_SEAL", "GEM_PIX_2"})

    @staticmethod
    def _is_fife_asb_url(url: str) -> bool:
        try:
            parsed = urlsplit(str(url or "").strip())
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and (
            host.endswith("googleusercontent.com") or host == "flow.google.com"
        ) and parsed.path.startswith("/asb/")

    @classmethod
    def _rewrite_fife_asb_url(cls, url: str, option: str = "s0") -> str:
        """Rewrite ``lh3.googleusercontent.com/asb/...`` to ``flow.google.com/asb/...=s0``."""
        text = str(url or "").strip()
        if not text:
            return ""
        try:
            parsed = urlsplit(text)
        except ValueError:
            return text
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not parsed.path.startswith("/asb/"):
            return text
        if not (host.endswith("googleusercontent.com") or host == "flow.google.com"):
            return text
        path = parsed.path
        if option and not re.search(r"=[A-Za-z0-9,_-]+$", path):
            path = f"{path}={option}"
        return urlunsplit((parsed.scheme, "flow.google.com", path, parsed.query, parsed.fragment))

    @classmethod
    def _find_frontend_image_url(cls, value: Any) -> str:
        """Find a Flow image URL (``flow-content.google/image/...`` or FIFE ``/asb/...``)."""
        direct = cls._find_flow_content_url(value, "image")
        if direct:
            return direct
        if isinstance(value, str):
            return value if cls._is_fife_asb_url(value) else ""
        if isinstance(value, list):
            for item in value:
                found = cls._find_frontend_image_url(item)
                if found:
                    return found
        elif isinstance(value, dict):
            for item in value.values():
                found = cls._find_frontend_image_url(item)
                if found:
                    return found
        return ""

    @classmethod
    def _normalize_frontend_image_generation_response(cls, payload: Any) -> Dict[str, Any]:
        """Accept both legacy ``flow-content.google/image/`` and 2026-12 FIFE ``/asb/`` URLs."""
        media_items = (
            payload[0]
            if isinstance(payload, list) and payload and isinstance(payload[0], list)
            else []
        )
        media: List[Dict[str, Any]] = []
        for item in media_items:
            if not isinstance(item, list) or not item:
                continue
            media_id = str(item[0] or "").strip()
            image_url = cls._find_frontend_image_url(item)
            if media_id and image_url:
                media.append(
                    {
                        "name": media_id,
                        "image": {"generatedImage": {"fifeUrl": image_url}},
                    }
                )
        if not media:
            code = cls._extract_frontend_rpc_error_code(payload) or _find_public_error_code(payload)
            if code:
                _, desc, _ = classify_public_error(code)
                raise RuntimeError(f"{desc} [{code}]")
            shape = _summarize_payload_shape(payload)
            raise RuntimeError(
                f"Flow frontend image RPC returned no downloadable media (shape={shape})"
            )
        return {"media": media, "frontendRpc": "ogiZ0b"}

    @staticmethod
    def _map_frontend_image_aspect_ratio(aspect_ratio: str) -> int:
        key = str(aspect_ratio or "").strip().upper()
        if key in FRONTEND_IMAGE_ASPECT_PROTO_MAP:
            return FRONTEND_IMAGE_ASPECT_PROTO_MAP[key]
        raise ValueError(f"Unsupported Flow image aspect ratio: {aspect_ratio}")

    def _build_frontend_image_generation_argument(
        self,
        *,
        project_id: str,
        prompt: str,
        model_name: str,
        aspect_ratio: str,
        recaptcha_token: str,
        session_id: str,
        image_inputs: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Any]:
        import random
        import uuid

        argument = super()._build_frontend_image_generation_argument(
            project_id=project_id,
            prompt=prompt,
            model_name=model_name,
            aspect_ratio=aspect_ratio,
            recaptcha_token=recaptcha_token,
            session_id=session_id,
            image_inputs=image_inputs,
        )
        opts = CURRENT_REQUEST_OPTIONS.get() or {}
        request = argument[1][0]
        thinking_level = opts.get("thinking_level")
        if thinking_level:
            proto_val = BELUGA_THINKING_PROTO_MAP.get(thinking_level)
            if proto_val is not None and model_name in BELUGA_THINKING_MODELS:
                # Flow ogiZ0b slot 14 (1-based proto field 15): 1=minimal, 2=low, 3=medium, 4=high.
                while len(request) <= 14:
                    request.append(None)
                request[14] = proto_val

        native_res = opts.get("active_image_resolution")
        if native_res and model_name == "BELUGA_THINKING_MED":
            res_val = IMAGE_NATIVE_RES_PROTO_MAP.get(str(native_res).lower())
            if res_val is not None:
                # Flow ogiZ0b slot 17 (1-based proto field 18): 1=1k, 2=2k.
                while len(request) <= 17:
                    request.append(None)
                request[17] = res_val

        count = int(opts.get("count") or 1)
        if count > 1:
            batch_requests = [request]
            for _ in range(1, count):
                cloned = list(request)
                # Flow _.VPb uses an independent random seed (slot 3) and request UUID (slot 13) per image.
                cloned[3] = random.randint(1, 2147483647)
                cloned[13] = str(uuid.uuid4()).upper()
                batch_requests.append(cloned)
            argument[1] = batch_requests
        return argument

    @staticmethod
    def _resolve_nzlxg_paygate_tier(values: List[Any], credits: int) -> str:
        """Decode Google Flow nzlxg tier enums instead of guessing from credits > 0."""
        tier_code = (
            values[1]
            if len(values) > 1 and isinstance(values[1], int) and not isinstance(values[1], bool)
            else None
        )
        service_tier = (
            values[3]
            if len(values) > 3 and isinstance(values[3], int) and not isinstance(values[3], bool)
            else None
        )
        # Flow boq_1.js s0a map: 1=ONE, 2=TWO, 3=NOT_PAID, 4=UNSUBSCRIBED_WITH_CREDITS, 5=ZERO.
        if tier_code == 1:
            return "PAYGATE_TIER_ONE"
        if tier_code == 2:
            return "PAYGATE_TIER_TWO"
        if tier_code in (3, 4, 5):
            return "PAYGATE_TIER_NOT_PAID"
        if service_tier == 2:
            return "PAYGATE_TIER_ONE"
        if service_tier == 3:
            return "PAYGATE_TIER_TWO"
        if service_tier == 1:
            return "PAYGATE_TIER_NOT_PAID"
        if tier_code in (6, 7, 8):
            return "PAYGATE_TIER_ONE"
        return "PAYGATE_TIER_ONE" if credits > 0 else "PAYGATE_TIER_NOT_PAID"

    async def get_credits(
        self,
        at: str = "",
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload = await self._current_rpc(
            rpc_id="nzlxg",
            argument=[],
            google_cookies=google_cookies,
            token_id=token_id,
        )
        values = payload if isinstance(payload, list) else []
        credits = next(
            (
                int(value)
                for value in values
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            ),
            0,
        )
        return {
            "credits": credits,
            "userPaygateTier": self._resolve_nzlxg_paygate_tier(values, credits),
            "frontendRpc": "nzlxg",
        }

    @staticmethod
    def _frontend_video_resolution(resolution: Optional[str]) -> Optional[int]:
        normalized = str(resolution or "").strip().upper()
        if not normalized:
            return None
        if "360" in normalized:
            return 4
        if "720" in normalized:
            return 1
        if "1080" in normalized:
            return 2
        if "4K" in normalized:
            return 3
        return None

    def _build_frontend_video_generation_argument(
        self,
        *,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        recaptcha_token: str,
        session_id: str,
        mode: str = "text",
        reference_media_ids: Optional[List[str]] = None,
        start_media_id: Optional[str] = None,
        end_media_id: Optional[str] = None,
        video_media_id: Optional[str] = None,
        resolution: Optional[str] = None,
        output_spec: Optional[Any] = None,
    ) -> Tuple[str, List[Any]]:
        opts = CURRENT_REQUEST_OPTIONS.get()
        effective_resolution = resolution
        if effective_resolution is None and opts and opts.get("active_resolution"):
            effective_resolution = opts["active_resolution"]

        rpc_id, argument = super()._build_frontend_video_generation_argument(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            recaptcha_token=recaptcha_token,
            session_id=session_id,
            mode=mode,
            reference_media_ids=reference_media_ids,
            start_media_id=start_media_id,
            end_media_id=end_media_id,
            video_media_id=video_media_id,
            resolution=effective_resolution,
            output_spec=output_spec,
        )

        normalized_mode = str(mode or "text").strip().lower()
        res_enum = self._frontend_video_resolution(effective_resolution)
        wn_value = _resolution_proto_value(res_enum)
        request = argument[0][0]

        if normalized_mode == "upsample":
            # Flow p0UkFb slot 6 (1-based field 7) is target resolution: 1=720p, 2=1080p, 3=4K.
            if res_enum in (1, 2, 3):
                request[6] = res_enum
        elif normalized_mode == "references":
            request[11] = wn_value
        elif normalized_mode == "start":
            request[9] = wn_value
        elif normalized_mode == "start_end":
            while len(request) <= 9:
                request.append(None)
            request[9] = wn_value
        elif normalized_mode == "text":
            request[7] = wn_value

        return rpc_id, argument

    @staticmethod
    def _normalize_upload_aspect(aspect_ratio: Optional[str]) -> str:
        raw = str(aspect_ratio or "").strip()
        if raw.startswith("VIDEO_"):
            return "IMAGE_" + raw[len("VIDEO_"):]
        return raw

    async def _ensure_upload_cache_table(self) -> Optional[Any]:
        db = getattr(self, "db", None)
        if db is None or not hasattr(db, "_connect"):
            return None
        if not getattr(self, "_upload_cache_table_ready", False):
            async with db._connect(write=True) as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS gflow_uploaded_media_cache (
                        sha256 TEXT NOT NULL,
                        aspect_ratio TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        token_id INTEGER NOT NULL,
                        media_id TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY (sha256, aspect_ratio, project_id, token_id)
                    )
                    """
                )
                await conn.commit()
            self._upload_cache_table_ready = True
        return db

    async def _lookup_persistent_upload(
        self, digest: str, aspect_key: str, project_key: str, token_key: int
    ) -> Optional[str]:
        if not project_key:
            return None
        try:
            db = await self._ensure_upload_cache_table()
            if db is None:
                return None
            async with db._connect() as conn:
                cur = await conn.execute(
                    """
                    SELECT media_id FROM gflow_uploaded_media_cache
                    WHERE sha256 = ? AND aspect_ratio = ? AND project_id = ? AND token_id = ?
                    """,
                    (digest, aspect_key, project_key, token_key),
                )
                row = await cur.fetchone()
                return str(row[0]).strip() if row and row[0] else None
        except Exception:
            return None

    async def _save_persistent_upload(
        self, digest: str, aspect_key: str, project_key: str, token_key: int, media_id: str
    ) -> None:
        if not project_key or not media_id:
            return
        try:
            db = await self._ensure_upload_cache_table()
            if db is None:
                return
            async with db._connect(write=True) as conn:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO gflow_uploaded_media_cache
                        (sha256, aspect_ratio, project_id, token_id, media_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (digest, aspect_key, project_key, token_key, media_id, time.time()),
                )
                await conn.commit()
        except Exception:
            pass

    @staticmethod
    def _record_uploaded_media(
        opts: Optional[Dict[str, Any]],
        *,
        media_id: str,
        project_id: str,
        sha256: Optional[str] = None,
        reused: bool = False,
    ) -> None:
        if opts is None or not media_id:
            return
        entry: Dict[str, Any] = {
            "media_id": media_id,
            "project_id": project_id,
            "reused": reused,
        }
        if sha256:
            entry["sha256"] = sha256
        opts.setdefault("uploaded_media", []).append(entry)

    async def upload_image(
        self,
        at: str,
        image_bytes: bytes,
        aspect_ratio: str = "IMAGE_ASPECT_RATIO_LANDSCAPE",
        project_id: Optional[str] = None,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> str:
        opts = CURRENT_REQUEST_OPTIONS.get()
        project_key = str(project_id or "").strip()
        token_key = int(token_id or 0)
        aspect_key = self._normalize_upload_aspect(aspect_ratio)

        if isinstance(image_bytes, (bytes, bytearray)) and bytes(image_bytes).startswith(_SENTINEL_PREFIX):
            mid = bytes(image_bytes)[len(_SENTINEL_PREFIX):].decode("utf-8")
            self._record_uploaded_media(opts, media_id=mid, project_id=project_key, reused=True)
            return mid

        digest = None
        cache_key = None
        if isinstance(image_bytes, (bytes, bytearray)):
            digest = hashlib.sha256(bytes(image_bytes)).hexdigest()
            cache_key = (digest, aspect_key, project_key, token_key)
            if opts is not None:
                cached = opts["upload_cache"].get(cache_key)
                if cached:
                    self._record_uploaded_media(
                        opts, media_id=cached, project_id=project_key, sha256=digest, reused=True
                    )
                    return cached

            persisted = await self._lookup_persistent_upload(digest, aspect_key, project_key, token_key)
            if persisted:
                if opts is not None:
                    opts["upload_cache"][cache_key] = persisted
                self._record_uploaded_media(
                    opts, media_id=persisted, project_id=project_key, sha256=digest, reused=True
                )
                return persisted

        media_id = await super().upload_image(
            at,
            image_bytes,
            aspect_ratio,
            project_id=project_id,
            token_id=token_id,
            google_cookies=google_cookies,
        )
        if media_id and digest is not None:
            if opts is not None and cache_key is not None:
                opts["upload_cache"][cache_key] = media_id
            await self._save_persistent_upload(digest, aspect_key, project_key, token_key, media_id)
            self._record_uploaded_media(
                opts, media_id=media_id, project_id=project_key, sha256=digest, reused=False
            )
        return media_id

    async def _resolve_public_image_item_url(
        self,
        item: Dict[str, Any],
        *,
        google_cookies: Optional[str],
        token_id: Optional[int],
        project_id: Optional[str],
    ) -> None:
        if not isinstance(item, dict):
            return
        mid = str(item.get("name") or "").strip()
        gen_img = (item.get("image") or {}).get("generatedImage")
        if not isinstance(gen_img, dict):
            return
        current_url = str(gen_img.get("fifeUrl") or "").strip()
        if current_url.startswith("https://flow-content.google/"):
            return
        if mid and hasattr(self, "get_media"):
            for attempt in range(2):
                try:
                    media = await self.get_media(
                        "",
                        mid,
                        google_cookies=google_cookies,
                        token_id=token_id,
                        project_id=project_id,
                    )
                    resolved = str(
                        (((media or {}).get("image") or {}).get("generatedImage") or {}).get("fifeUrl")
                        or ""
                    ).strip()
                    if resolved.startswith("https://flow-content.google/"):
                        gen_img["fifeUrl"] = resolved
                        return
                    if resolved and self._is_fife_asb_url(resolved):
                        current_url = resolved
                    break
                except Exception as exc:
                    if attempt == 0 and ("code=[5]" in str(exc) or "NOT_FOUND" in str(exc).upper()):
                        await asyncio.sleep(0.6)
                        continue
                    break
        if current_url and self._is_fife_asb_url(current_url):
            gen_img["fifeUrl"] = self._rewrite_fife_asb_url(current_url, option="s0")

    async def generate_image(self, *args, **kwargs):
        result, session_id, trace = await super().generate_image(*args, **kwargs)
        if isinstance(result, dict):
            media = result.get("media") or []
            pending = [
                self._resolve_public_image_item_url(
                    item,
                    google_cookies=kwargs.get("google_cookies"),
                    token_id=kwargs.get("token_id"),
                    project_id=kwargs.get("project_id"),
                )
                for item in media
                if isinstance(item, dict)
                and not str(((item.get("image") or {}).get("generatedImage") or {}).get("fifeUrl") or "").startswith(
                    "https://flow-content.google/"
                )
            ]
            if pending:
                await asyncio.gather(*pending)
        opts = CURRENT_REQUEST_OPTIONS.get()
        if opts is not None and isinstance(result, dict):
            media = result.get("media") or []
            extracted_list = []
            for item in media:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("name") or "").strip()
                fife_url = str(
                    ((item.get("image") or {}).get("generatedImage") or {}).get("fifeUrl") or ""
                ).strip()
                if mid or fife_url:
                    extracted_list.append({"media_id": mid, "url": fife_url})
            opts["generated_media"] = extracted_list
            opts["generation_session_id"] = session_id
            if extracted_list and extracted_list[0].get("media_id"):
                opts["last_media"] = {
                    "type": "image",
                    "media_id": extracted_list[0]["media_id"],
                    "project_id": kwargs.get("project_id"),
                }
        return result, session_id, trace

    @classmethod
    def _normalize_frontend_video_status(
        cls,
        payload: Any,
        previous_operations: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        normalized = super()._normalize_frontend_video_status(payload, previous_operations)
        opts = CURRENT_REQUEST_OPTIONS.get()
        for op in normalized.get("operations") or []:
            op_body = op.get("operation") or {}
            err = op_body.get("error")
            if isinstance(err, dict) and err.get("code"):
                code = str(err["code"]).strip()
                _, desc, _ = classify_public_error(code, err.get("message", ""))
                err["message"] = f"{desc} [{code}]"
            video = ((op_body.get("metadata") or {}).get("video") or {})
            if opts is not None and video.get("fifeUrl"):
                opts["last_media"] = {
                    "type": "video",
                    "media_id": video.get("mediaGenerationId") or op.get("name"),
                    "project_id": op.get("projectId"),
                    "video_url": video.get("fifeUrl"),
                }
        return normalized

    @classmethod
    def _is_media_record_id(cls, value: Any) -> bool:
        """Accept ``<uuid>``, ``<uuid>_upsampled``, and ``<uuid>_<res>_upsampled``."""
        text = str(value or "").strip()
        if not text:
            return False
        text = _UPSAMPLED_RECORD_RE.sub("", text)
        return cls._is_uuid(text)

    @classmethod
    def _extract_frontend_video_records(
        cls,
        payload: Any,
        project_id: Optional[str] = None,
    ) -> List[List[Any]]:
        """Extract Flow video records allowing ``_720p_upsampled`` suffixes and optional workflow IDs."""
        records: List[List[Any]] = []

        def walk(value: Any) -> None:
            if isinstance(value, list):
                if len(value) >= 2 and cls._is_media_record_id(value[0]):
                    project_ok = (
                        cls._is_uuid(value[1])
                        if project_id is None
                        else str(value[1] or "") == project_id
                    )
                    third_ok = (
                        len(value) == 2
                        or value[2] is None
                        or str(value[2] or "").strip() == ""
                        or cls._is_uuid(value[2])
                    )
                    if project_ok and third_ok:
                        normalized_record = list(value)
                        if len(normalized_record) == 2:
                            normalized_record.append(None)
                        records.append(normalized_record)
                        return
                for item in value:
                    walk(item)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)

        walk(payload)
        unique: List[List[Any]] = []
        seen = set()
        for record in records:
            key = str(record[0])
            if key not in seen:
                seen.add(key)
                unique.append(record)
        return unique

    @classmethod
    def _normalize_frontend_video_submission(
        cls,
        payload: Any,
        *,
        project_id: str,
        aspect_ratio: str,
        model_key: str,
        rpc_id: str = "YhhmEf",
    ) -> Dict[str, Any]:
        """Classify nested PUBLIC_ERRORs and include structural diagnostics on empty submissions."""
        try:
            return super()._normalize_frontend_video_submission(
                payload,
                project_id=project_id,
                aspect_ratio=aspect_ratio,
                model_key=model_key,
                rpc_id=rpc_id,
            )
        except RuntimeError as exc:
            if "returned no generation operations" not in str(exc):
                raise
            code = cls._extract_frontend_rpc_error_code(payload) or _find_public_error_code(payload)
            if code:
                _, desc, _ = classify_public_error(code)
                raise RuntimeError(f"{desc} [{code}]") from exc
            shape = _summarize_payload_shape(payload)
            raise RuntimeError(
                f"Flow frontend video RPC returned no generation operations (rpc={rpc_id}, shape={shape})"
            ) from exc


class Flow2026HandlerMixin:
    """Mixin over ``GenerationHandler`` supporting explicit video_mode, 360p, and media_ids."""

    _NON_ACCOUNT_ERROR_MARKERS = (
        "public_error_unsafe_",
        "public_error_prominent_people",
        "public_error_vertex_",
        "public_error_sexual",
        "public_error_minor",
        "public_error_photoreal",
        "public_error_ip_",
        "public_error_danger",
        "public_error_violence",
        "public_error_reputational",
        "public_error_audio_filtered",
        "public_error_non_english_prompt",
        "public_error_model_access_denied",
        "returned no downloadable media",
        "returned no generation operations",
        "content safety filter",
        "person safety filter",
        "thinking_level=",
        "requires a paid google flow account",
    )

    def _should_count_token_error(self, error: Exception) -> bool:
        """Do not penalize or ban accounts on prompt safety filters, model access limits, or parser errors."""
        parent_fn = getattr(super(), "_should_count_token_error", None)
        if callable(parent_fn) and not parent_fn(error):
            return False
        error_text = str(error or "").strip().lower()
        if error_text and any(marker in error_text for marker in self._NON_ACCOUNT_ERROR_MARKERS):
            return False
        return True

    async def _download_authenticated_asb_to_cache(
        self,
        url: str,
        *,
        token: Any,
        response_state: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        """Fallback for cookie-gated ``flow.google.com/asb/...`` URLs when ``as29s`` is unavailable."""
        if not Flow2026ClientMixin._is_fife_asb_url(url) or not getattr(self, "file_cache", None):
            return None
        from curl_cffi.requests import AsyncSession
        from src.core.tls import tls_verify_param
        from src.services.browser_cookie_utils import serialize_cookie_header_for_url

        target_url = Flow2026ClientMixin._rewrite_fife_asb_url(url, option="s0")
        cookie_header = serialize_cookie_header_for_url(
            getattr(token, "google_cookies", None), target_url
        )
        if not cookie_header:
            return None
        headers = {
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Cookie": cookie_header,
            "Referer": "https://flow.google.com/",
        }
        proxy_url = None
        if hasattr(self.file_cache, "_resolve_download_proxy"):
            proxy_url = await self.file_cache._resolve_download_proxy("image")
        impersonate = (
            self.flow_client._resolve_runtime_impersonate()
            if getattr(self, "flow_client", None) and hasattr(self.flow_client, "_resolve_runtime_impersonate")
            else "chrome120"
        )
        async with AsyncSession(trust_env=False) as session:
            resp = await session.get(
                target_url,
                headers=headers,
                proxy=proxy_url,
                timeout=30,
                impersonate=impersonate,
                verify=tls_verify_param(),
            )
        if resp.status_code != 200 or not str(resp.headers.get("content-type") or "").startswith("image/"):
            return None
        encoded = base64.b64encode(resp.content).decode("ascii")
        cached_filename = await self.file_cache.cache_base64_image(encoded, "")
        return f"{self._get_base_url(response_state)}/tmp/{cached_filename}"

    def _prepare_video_config_and_images(
        self,
        model_config: Dict[str, Any],
        images: Optional[List[bytes]],
        opts: Optional[Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], Optional[List[bytes]], Optional[str]]:
        cfg = dict(model_config)
        img_list = list(images or [])
        video_mode = (opts or {}).get("video_mode")
        start_id = (opts or {}).get("start_media_id")
        end_id = (opts or {}).get("end_media_id")
        ref_ids = (opts or {}).get("media_ids") or []

        # Inject pre-uploaded media_ids as sentinels preserving slot order when mixed with uploads.
        if video_mode == "frames":
            if start_id and end_id:
                img_list = [make_media_id_sentinel(start_id), make_media_id_sentinel(end_id)]
            elif start_id:
                img_list = [make_media_id_sentinel(start_id)] + img_list
            elif end_id:
                if not img_list:
                    return cfg, img_list, "end_media_id requires start_media_id or a start image"
                img_list = [img_list[0], make_media_id_sentinel(end_id)]
            elif ref_ids:
                img_list = [make_media_id_sentinel(mid) for mid in ref_ids] + img_list

            count = len(img_list)
            if count < 1 or count > 2:
                return (
                    cfg,
                    img_list,
                    f"Frames mode requires 1 (start) or 2 (start + end) images, got {count}",
                )
            if count == 2:
                start_end_key = cfg.get("start_end_model_key")
                if not start_end_key and cfg.get("video_type") == "i2v":
                    start_end_key = cfg.get("model_key")
                if not start_end_key:
                    return (
                        cfg,
                        img_list,
                        "This model/duration does not support start+end frames (Omni 1.2 supports start+end up to 10s; use 1 start frame or elements mode for 11-15s)",
                    )
                cfg["model_key"] = start_end_key
            else:
                start_key = cfg.get("start_frame_model_key")
                if start_key:
                    cfg["model_key"] = start_key
                elif cfg.get("video_type") != "i2v":
                    return cfg, img_list, "This model does not support start-frame mode"
            cfg["video_type"] = "i2v"
            cfg["min_images"] = 1
            cfg["max_images"] = 2
            cfg["supports_images"] = True

        elif video_mode == "elements":
            if ref_ids:
                img_list = [make_media_id_sentinel(mid) for mid in ref_ids] + img_list
            count = len(img_list)
            if count < 1:
                return cfg, img_list, "Elements mode requires at least 1 reference image or media_id"
            ref_key = cfg.get("reference_model_key")
            if not ref_key and cfg.get("video_type") == "r2v":
                ref_key = cfg.get("model_key")
            if not ref_key:
                return cfg, img_list, "This model/duration does not support elements (multi-reference) mode"
            max_imgs = cfg.get("max_images") or 3
            if cfg.get("model_family") == "omni-1.2-flash":
                max_imgs = OMNI_12_MAX_REFERENCES
            elif "veo_3_1_r2v_lite" in ref_key:
                max_imgs = 3
            if count > max_imgs:
                return cfg, img_list, f"Elements mode supports at most {max_imgs} images, got {count}"
            cfg["video_type"] = "r2v"
            cfg["model_key"] = ref_key
            cfg["min_images"] = 1
            cfg["max_images"] = max_imgs
            cfg["supports_images"] = True

        elif video_mode == "text":
            cfg["video_type"] = "t2v"
            cfg["supports_images"] = False
            img_list = []

        else:
            # Default behavior when video_mode is omitted, still supporting pre-uploaded media_ids.
            if ref_ids and not img_list:
                img_list = [make_media_id_sentinel(mid) for mid in ref_ids]

        if opts is not None:
            opts["effective_video_mode"] = cfg.get("video_type")
            opts["active_resolution"] = cfg.get("resolution") or opts.get("resolution")

        return cfg, (img_list if img_list else None), None

    async def _finalize_extra_batch_image(
        self,
        item: Dict[str, Any],
        *,
        token: Any,
        project_id: str,
        cfg: Dict[str, Any],
        session_id: Optional[str],
        response_state: Optional[Dict[str, Any]],
    ) -> str:
        """Upsample (when requested) and cache an additional image from a batch ogiZ0b reply."""
        from src.core.account_tiers import normalize_user_paygate_tier
        from src.core.config import config

        image_url = str(item.get("url") or "").strip()
        media_id = str(item.get("media_id") or "").strip()
        upsample_resolution = cfg.get("upsample")
        if upsample_resolution and media_id:
            resolution_name = "4K" if "4K" in str(upsample_resolution).upper() else "2K"
            normalized_tier = normalize_user_paygate_tier(getattr(token, "user_paygate_tier", None))
            max_retries = max(1, int(getattr(config, "flow_max_retries", 1) or 1))
            for retry_attempt in range(max_retries):
                try:
                    encoded_image = await self.flow_client.upsample_image(
                        at=getattr(token, "at", ""),
                        project_id=project_id,
                        media_id=media_id,
                        target_resolution=upsample_resolution,
                        user_paygate_tier=normalized_tier,
                        session_id=session_id,
                        token_id=getattr(token, "id", None),
                        google_cookies=getattr(token, "google_cookies", None),
                    )
                    if encoded_image:
                        if str(encoded_image).startswith("https://"):
                            return str(encoded_image)
                        try:
                            cached_filename = await self.file_cache.cache_base64_image(
                                encoded_image, resolution_name
                            )
                            return f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                        except Exception:
                            return f"data:image/jpeg;base64,{encoded_image}"
                    break
                except Exception as exc:
                    retry_reason = self.flow_client._get_retry_reason(str(exc))
                    if retry_reason and retry_attempt < max_retries - 1:
                        import asyncio
                        await asyncio.sleep(1)
                        continue
                    break

        if getattr(config, "cache_enabled", False) and image_url:
            try:
                cached_filename = await self.file_cache.download_and_cache(image_url, "image")
                return f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
            except Exception:
                pass
        if Flow2026ClientMixin._is_fife_asb_url(image_url):
            cached = await self._download_authenticated_asb_to_cache(
                image_url, token=token, response_state=response_state
            )
            if cached:
                return cached
        return image_url

    @staticmethod
    def _rewrite_batch_image_chunk(chunk: Any, urls: List[str], stream: bool) -> Any:
        import json as _json

        markdown = "\n".join(f"![Generated Image {idx}]({u})" for idx, u in enumerate(urls, 1))
        if stream:
            if not isinstance(chunk, str) or not chunk.startswith("data: "):
                return chunk
            body = chunk[6:].strip()
            if not body or body == "[DONE]":
                return chunk
            try:
                parsed = _json.loads(body)
            except (ValueError, TypeError):
                return chunk
            choices = parsed.get("choices") if isinstance(parsed, dict) else None
            if not isinstance(choices, list) or not choices:
                return chunk
            if choices[0].get("finish_reason") != "stop":
                return chunk
            delta = choices[0].get("delta")
            if isinstance(delta, dict) and "![Generated Image](" in str(delta.get("content") or ""):
                delta["content"] = markdown
                return f"data: {_json.dumps(parsed, ensure_ascii=False)}\n\n"
            return chunk

        if isinstance(chunk, str):
            try:
                parsed = _json.loads(chunk)
            except (ValueError, TypeError):
                return chunk
            choices = parsed.get("choices") if isinstance(parsed, dict) else None
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message")
                if isinstance(msg, dict) and "![Generated Image](" in str(msg.get("content") or ""):
                    msg["content"] = markdown
                    return _json.dumps(parsed, ensure_ascii=False)
        return chunk

    @staticmethod
    def _extract_single_image_url_from_chunk(chunk: Any, stream: bool) -> Optional[str]:
        import json as _json

        text = ""
        if stream:
            if isinstance(chunk, str) and chunk.startswith("data: "):
                try:
                    parsed = _json.loads(chunk[6:].strip())
                    choices = parsed.get("choices") or []
                    if choices and choices[0].get("finish_reason") == "stop":
                        text = str(((choices[0].get("delta") or {}).get("content")) or "")
                except (ValueError, TypeError):
                    return None
        elif isinstance(chunk, str):
            try:
                parsed = _json.loads(chunk)
                choices = parsed.get("choices") or []
                if choices:
                    text = str(((choices[0].get("message") or {}).get("content")) or "")
            except (ValueError, TypeError):
                return None
        match = re.search(r"!\[Generated Image\]\(([^)\s]+)\)", text)
        return match.group(1) if match else None

    async def _handle_image_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        **kwargs,
    ):
        opts = CURRENT_REQUEST_OPTIONS.get()
        cfg = dict(model_config)
        thinking_level = (opts or {}).get("thinking_level")
        if thinking_level:
            if cfg.get("model_name") not in BELUGA_THINKING_MODELS:
                err = (
                    f"thinking_level='{thinking_level}' is only supported with "
                    "gflow-nano-banana-2.1 (Nano Banana 2.1) or gflow-nano-banana-3 (Nano Banana 3)"
                )
                self._mark_generation_failed(kwargs.get("generation_result"), err)
                yield self._create_error_response(err, status_code=400)
                return
            if cfg.get("model_name") == "BELUGA_THINKING_MED" and thinking_level in ("low", "high"):
                raw_tier = getattr(token, "user_paygate_tier", None)
                if raw_tier:
                    from src.core.account_tiers import normalize_user_paygate_tier

                    if normalize_user_paygate_tier(raw_tier) == "PAYGATE_TIER_NOT_PAID":
                        err = (
                            f"thinking_level='{thinking_level}' on gflow-nano-banana-3 (Nano Banana 3) "
                            "requires a paid Google Flow account (Pro or Ultra)"
                        )
                        self._mark_generation_failed(kwargs.get("generation_result"), err)
                        yield self._create_error_response(err, status_code=403)
                        return
        img_list = list(images or [])
        ref_ids = (opts or {}).get("media_ids") or []
        if ref_ids:
            img_list = [make_media_id_sentinel(mid) for mid in ref_ids] + img_list

        prev_res = opts.get("active_image_resolution") if opts is not None else None
        if opts is not None:
            opts["active_image_resolution"] = cfg.get("native_image_resolution")
        try:
            async for chunk in super()._handle_image_generation(
                token,
                project_id,
                cfg,
                prompt,
                img_list if img_list else None,
                stream,
                **kwargs,
            ):
                generated_media = (opts or {}).get("generated_media") or []
                single_url = self._extract_single_image_url_from_chunk(chunk, stream)
                if single_url and Flow2026ClientMixin._is_fife_asb_url(single_url) and len(generated_media) <= 1:
                    cached = await self._download_authenticated_asb_to_cache(
                        single_url, token=token, response_state=kwargs.get("response_state")
                    )
                    if cached:
                        if opts is not None:
                            opts["generated_images"] = [
                                {"media_id": (generated_media[0].get("media_id") if generated_media else "")}
                            ]
                        chunk = chunk.replace(single_url, cached)
                first_url = (
                    single_url
                    if len(generated_media) > 1
                    else None
                )
                if first_url and len(generated_media) > 1:
                    if Flow2026ClientMixin._is_fife_asb_url(first_url):
                        cached_first = await self._download_authenticated_asb_to_cache(
                            first_url, token=token, response_state=kwargs.get("response_state")
                        )
                        if cached_first:
                            first_url = cached_first
                    all_urls = [first_url]
                    for extra_item in generated_media[1:]:
                        extra_url = await self._finalize_extra_batch_image(
                            extra_item,
                            token=token,
                            project_id=project_id,
                            cfg=cfg,
                            session_id=(opts or {}).get("generation_session_id"),
                            response_state=kwargs.get("response_state"),
                        )
                        all_urls.append(extra_url)
                    if opts is not None:
                        opts["generated_images"] = [
                            {
                                "media_id": item.get("media_id") or "",
                                **({"url": u} if str(u).startswith("https://") else {}),
                            }
                            for item, u in zip(generated_media, all_urls)
                        ]
                    chunk = self._rewrite_batch_image_chunk(chunk, all_urls, stream)
                yield chunk
        finally:
            if opts is not None:
                opts["active_image_resolution"] = prev_res

    async def _handle_video_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        **kwargs,
    ):
        opts = CURRENT_REQUEST_OPTIONS.get()
        prepared_cfg, prepared_images, err = self._prepare_video_config_and_images(
            model_config, images, opts
        )
        if err:
            if stream:
                yield self._create_stream_chunk(f"{err}\n")
            self._mark_generation_failed(kwargs.get("generation_result"), err)
            yield self._create_error_response(err, status_code=400)
            return

        # Allow retry budget for Vertex output filter too while leaving sexual/upload errors non-retried.
        generation_result = kwargs.get("generation_result")
        async for chunk in super()._handle_video_generation(
            token,
            project_id,
            prepared_cfg,
            prompt,
            prepared_images,
            stream,
            **kwargs,
        ):
            # Upstream GenerationHandler only checks 2 codes; if Vertex output filter
            # triggered and retry budget remains, mark pending retry cleanly.
            if (
                isinstance(generation_result, dict)
                and not generation_result.get("success")
                and not generation_result.get("_unsafe_retry_pending")
                and "PUBLIC_ERROR_VERTEX_SAFETY_FILTER_TRIGGERED" in str(generation_result.get("error_message") or "")
                and int(generation_result.get("_unsafe_retry_remaining", 0) or 0) > 0
            ):
                generation_result["_unsafe_retry_remaining"] = int(generation_result["_unsafe_retry_remaining"]) - 1
                generation_result["_unsafe_retry_pending"] = True
                generation_result["error_emitted"] = False
                if stream:
                    yield self._create_stream_chunk(
                        "Output safety filter rejected attempt; retrying with cached media...\n"
                    )
                return
            yield chunk
