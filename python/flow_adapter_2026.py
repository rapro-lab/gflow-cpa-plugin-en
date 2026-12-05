"""Plugin-layer extensions for Google Flow 2026-12 models, modes, and diagnostics.

All upstream files under ``python/flow2api`` remain hash-pinned; this module
registers Omni 1.2 Flash (3-15s, 360p/720p), explicit frames vs. elements
routing, mediaId reuse, resolution enum alignment, and granular
``PUBLIC_ERROR_*`` safety diagnostics through plugin mixins and adapters.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import re
import time
from typing import Any, Dict, List, Optional, Tuple


CURRENT_REQUEST_OPTIONS: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "gflow_request_options", default=None
)

OMNI_12_MIN_DURATION = 3
OMNI_12_MAX_DURATION = 15
OMNI_12_MAX_FRAMES_START_END_DURATION = 10
OMNI_12_MAX_REFERENCES = 10
IMAGE_MAX_REFERENCES = 10

BELUGA_THINKING_PROTO_MAP: Dict[str, int] = {
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
}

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


def normalize_thinking_level(value: Any) -> Optional[str]:
    """Normalize Nano Banana 2.1 reasoning level into ``minimal``, ``low``, ``medium``, ``high``, or ``None``."""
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

    return {
        "video_mode": video_mode,
        "resolution": resolution,
        "thinking_level": thinking_level,
        "start_media_id": start_media_id,
        "end_media_id": end_media_id,
        "media_ids": media_ids,
        "upload_cache": {},
        "uploaded_media": [],
        "last_media": None,
        "effective_video_mode": None,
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
    """Register Omni 1.2 Flash (3-15s, 360p/720p) and align image/lite limits."""
    # Update image models to allow up to 10 reference images (matching live HTrJv).
    for cfg in model_config.values():
        if cfg.get("type") == "image" and cfg.get("supports_images"):
            if (cfg.get("max_images") or 0) < IMAGE_MAX_REFERENCES:
                cfg["max_images"] = IMAGE_MAX_REFERENCES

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
        argument = super()._build_frontend_image_generation_argument(
            project_id=project_id,
            prompt=prompt,
            model_name=model_name,
            aspect_ratio=aspect_ratio,
            recaptcha_token=recaptcha_token,
            session_id=session_id,
            image_inputs=image_inputs,
        )
        opts = CURRENT_REQUEST_OPTIONS.get()
        thinking_level = (opts or {}).get("thinking_level")
        if thinking_level:
            proto_val = BELUGA_THINKING_PROTO_MAP.get(thinking_level)
            if proto_val is not None and model_name == "BELUGA":
                request = argument[1][0]
                # Flow ogiZ0b slot 14 (1-based proto field 15): 1=minimal, 2=low, 3=medium, 4=high.
                while len(request) <= 14:
                    request.append(None)
                request[14] = proto_val
        return argument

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

    async def generate_image(self, *args, **kwargs):
        result, session_id, trace = await super().generate_image(*args, **kwargs)
        opts = CURRENT_REQUEST_OPTIONS.get()
        if opts is not None and isinstance(result, dict):
            media = result.get("media") or []
            if media and isinstance(media[0], dict):
                media_id = str(media[0].get("name") or "").strip()
                if media_id:
                    opts["last_media"] = {
                        "type": "image",
                        "media_id": media_id,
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
            if cfg.get("model_name") != "BELUGA":
                err = (
                    f"thinking_level='{thinking_level}' is only supported with "
                    "gflow-nano-banana-2.1 (Nano Banana 2.1)"
                )
                self._mark_generation_failed(kwargs.get("generation_result"), err)
                yield self._create_error_response(err, status_code=400)
                return
        img_list = list(images or [])
        ref_ids = (opts or {}).get("media_ids") or []
        if ref_ids:
            img_list = [make_media_id_sentinel(mid) for mid in ref_ids] + img_list
        async for chunk in super()._handle_image_generation(
            token,
            project_id,
            cfg,
            prompt,
            img_list if img_list else None,
            stream,
            **kwargs,
        ):
            yield chunk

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
