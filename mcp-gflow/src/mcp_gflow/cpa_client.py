"""Async HTTP/SSE client for EasyCPA's gflow plugin endpoints."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence
import uuid

import httpx

from .config import Settings
from .media_tools import encode_image_data_uri, resolve_download_target, sha256_file


_VIDEO_TAG_RE = re.compile(
    r"<video\b[^>]*\bsrc=['\"]([^'\"]+)['\"][^>]*>",
    re.IGNORECASE,
)
_ATTR_MEDIA_ID_RE = re.compile(r"\bdata-media-id=['\"]([^'\"]+)['\"]", re.IGNORECASE)
_ATTR_SOURCE_ID_RE = re.compile(
    r"\bdata-source-media-id=['\"]([^'\"]+)['\"]", re.IGNORECASE
)
_IMG_TAG_RE = re.compile(
    r"(?:<img\b[^>]*\bsrc=['\"]([^'\"]+)['\"]|!\[[^\]]*\]\(([^)\s]+)\))",
    re.IGNORECASE,
)
_FLOW_CONTENT_URL_RE = re.compile(
    r"https://flow-content\.google/(image|video)/([0-9a-f-]+(?:_[a-z0-9]+)*)[^\s'\"<>)]*",
    re.IGNORECASE,
)
_TMP_MEDIA_RE = re.compile(r"(/tmp/[^\s'\"<>)]+)", re.IGNORECASE)
_DATA_IMAGE_URI_RE = re.compile(
    r"data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)",
    re.IGNORECASE,
)
_UPLOADED_MEDIA_COMMENT_RE = re.compile(
    r"<!--\s*gflow_uploaded_media:(\[.*?\])\s*-->",
    re.DOTALL,
)

DEFAULT_VIDEO_MODEL = "gflow-omni-1.2-flash"
DEFAULT_IMAGE_MODEL = "gflow-nano-banana-pro"

UPSCALE_MODEL_MAP = {
    "720p": "gflow-upscale-360p-to-720p",
    "360p_to_720p": "gflow-upscale-360p-to-720p",
    "1080p": "gflow-upscale-1080p",
    "4k": "gflow-upscale-4k",
}

CLASSIC_IMAGE_ASPECTS = ("1:1", "16:9", "9:16", "4:3", "3:4")
EXTENDED_IMAGE_ASPECTS = (
    "1:1",
    "16:9",
    "9:16",
    "4:3",
    "3:4",
    "3:2",
    "2:3",
    "4:5",
    "5:4",
    "21:9",
    "4:1",
    "1:4",
    "8:1",
    "1:8",
)

ASPECT_ALIASES = {
    "portrait": "9:16",
    "9:16": "9:16",
    "landscape": "16:9",
    "16:9": "16:9",
    "square": "1:1",
    "1:1": "1:1",
    "4:3": "4:3",
    "3:4": "3:4",
    "3:2": "3:2",
    "2:3": "2:3",
    "4:5": "4:5",
    "5:4": "5:4",
    "21:9": "21:9",
    "ultrawide": "21:9",
    "4:1": "4:1",
    "1:4": "1:4",
    "8:1": "8:1",
    "1:8": "1:8",
    "auto": "auto",
}


class CPAError(RuntimeError):
    """Base error raised for EasyCPA / gflow failures."""

    def __init__(self, code: str, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class CPAControlError(CPAError):
    """Error returned by gflow-project-control."""


class CPAGenerationError(CPAError):
    """Error returned while generating or upscaling media."""


class CPAManagementError(CPAError):
    """Error returned by EasyCPA plugin management routes."""


@dataclass
class ExtractedMedia:
    """Normalized media fields extracted from chat completion content/envelopes."""

    kind: str  # "image" | "video"
    url: Optional[str] = None
    data_uri: Optional[str] = None
    media_id: Optional[str] = None
    source_media_id: Optional[str] = None
    project_id: Optional[str] = None
    raw_text: str = ""
    uploaded_media: List[Dict[str, Any]] = field(default_factory=list)
    images: List[Dict[str, Any]] = field(default_factory=list)


def _parse_uploaded_media_comment(text: str) -> List[Dict[str, Any]]:
    if not text:
        return []
    items: List[Dict[str, Any]] = []
    for match in _UPLOADED_MEDIA_COMMENT_RE.finditer(text):
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, list):
                items.extend(entry for entry in parsed if isinstance(entry, dict))
        except Exception:
            continue
    return items


def normalize_aspect(aspect_ratio: Optional[str], *, allow_auto: bool = False) -> str:
    raw = str(aspect_ratio or "9:16").strip().lower()
    mapped = ASPECT_ALIASES.get(raw, raw)
    if mapped == "auto" and not allow_auto:
        return "9:16"
    return mapped


def normalize_image_count(value: Optional[int]) -> int:
    """Validate requested batch image count (1..4)."""
    if value is None:
        return 1
    if isinstance(value, bool):
        raise ValueError("count must be an integer between 1 and 4")
    try:
        count = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported count '{value}' (expected 1..4)") from exc
    if count < 1 or count > 4:
        raise ValueError(f"Unsupported count '{value}' (Google Flow supports 1 to 4 images per request)")
    return count


def normalize_thinking_level(value: Optional[str], *, model: str = "") -> Optional[str]:
    """Normalize Nano Banana 2.1 / 3 reasoning level and validate model support."""
    if value is None:
        return None
    raw = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if not raw or raw in {"default", "none", "off", "auto"}:
        return None
    mapping = {
        "minimal": "minimal",
        "min": "minimal",
        "low": "low",
        "baixo": "low",
        "medium": "medium",
        "med": "medium",
        "medio": "medium",
        "médio": "medium",
        "high": "high",
        "alto": "high",
        "max": "high",
    }
    normalized = mapping.get(raw)
    if normalized is None:
        raise ValueError(f"Unsupported thinking_level '{value}' (use minimal, low, medium, or high)")
    clean_model = str(model or "").strip().lower()
    if clean_model:
        if clean_model in {"gflow-nano-banana-3", "nano-banana-3"}:
            if normalized == "minimal":
                raise ValueError("gflow-nano-banana-3 supports thinking_level: low, medium, or high")
        elif clean_model not in {"gflow-nano-banana-2.1", "nano-banana-2.1"}:
            raise ValueError(
                "thinking_level is only supported with 'gflow-nano-banana-2.1' or 'gflow-nano-banana-3'"
            )
    return normalized


def validate_image_request(
    *,
    model: str,
    aspect_ratio: str,
    count: int = 1,
) -> None:
    """Fail fast on invalid image batch count or unsupported aspect ratio."""
    normalize_image_count(count)
    m = str(model or "").strip().lower()
    if m in {"gflow-nano-banana-2.1", "nano-banana-2.1", "gflow-nano-banana-3", "nano-banana-3"}:
        allowed = EXTENDED_IMAGE_ASPECTS
    elif m in {"gflow-nano-banana-pro", "nano-banana-pro", "gflow-nano-banana-2-lite", "nano-banana-2-lite"}:
        allowed = CLASSIC_IMAGE_ASPECTS
    else:
        return
    if aspect_ratio not in allowed:
        raise ValueError(
            f"Model '{model}' does not support aspect_ratio '{aspect_ratio}'. Supported: {', '.join(allowed)}"
        )


def validate_video_request(
    *,
    model: str,
    video_mode: str,
    duration: int,
    resolution: str,
    ref_count: int,
) -> None:
    """Fail fast on invalid duration, resolution, or reference count combinations."""
    m = model.lower()
    mode = video_mode.lower()
    res = resolution.lower()
    if mode not in {"auto", "text", "frames", "elements"}:
        raise ValueError(f"Unsupported video_mode '{video_mode}' (use auto|text|frames|elements)")

    if "omni-1.2" in m:
        if not 3 <= duration <= 15:
            raise ValueError("Omni 1.2 Flash supports durations from 3 to 15 seconds")
        if res not in {"360p", "720p"}:
            raise ValueError("Omni 1.2 Flash supports 360p or 720p resolution")
        if mode == "frames" and ref_count > 2:
            raise ValueError("frames mode accepts at most 2 images (start and optional end frame)")
        if mode == "frames" and ref_count == 2 and duration > 10:
            raise ValueError("Omni 1.2 Flash supports start+end frames only up to 10s")
        if ref_count > 10:
            raise ValueError("Omni 1.2 Flash accepts at most 10 reference images")
        return

    if "omni" in m:
        if duration not in {4, 6, 8, 10}:
            raise ValueError("Omni 1.1 Flash supports durations 4, 6, 8, or 10 seconds")
        if res != "720p":
            raise ValueError("Omni 1.1 Flash only supports 720p resolution")
        if ref_count > 3:
            raise ValueError("Omni 1.1 Flash accepts at most 3 reference images")
        return

    if "veo-3.1-lite" in m:
        if duration not in {4, 6, 8}:
            raise ValueError("Veo 3.1 Lite supports durations 4, 6, or 8 seconds")
        if res != "720p":
            raise ValueError("Veo 3.1 Lite only supports 720p resolution")
        max_refs = 3 if duration == 8 else 2
        if mode == "elements" and ref_count > max_refs:
            raise ValueError(f"Veo 3.1 Lite {duration}s accepts at most {max_refs} element images")
        if mode == "frames" and ref_count > 2:
            raise ValueError("frames mode accepts at most 2 images")


def extract_media_from_text(text: str) -> Optional[ExtractedMedia]:
    """Extract video/image URLs and mediaIds from OpenAI completion content."""
    if not text:
        return None
    uploaded = _parse_uploaded_media_comment(text)

    video_match = _VIDEO_TAG_RE.search(text)
    if video_match:
        tag = video_match.group(0)
        url = video_match.group(1)
        mid_match = _ATTR_MEDIA_ID_RE.search(tag)
        src_match = _ATTR_SOURCE_ID_RE.search(tag)
        media_id = mid_match.group(1) if mid_match else None
        if not media_id:
            flow_match = _FLOW_CONTENT_URL_RE.search(url)
            if flow_match:
                media_id = flow_match.group(2)
        return ExtractedMedia(
            kind="video",
            url=url,
            media_id=media_id,
            source_media_id=src_match.group(1) if src_match else None,
            raw_text=text,
            uploaded_media=uploaded,
        )

    flow_match = _FLOW_CONTENT_URL_RE.search(text)
    if flow_match:
        return ExtractedMedia(
            kind=flow_match.group(1).lower(),
            url=flow_match.group(0),
            media_id=flow_match.group(2),
            raw_text=text,
            uploaded_media=uploaded,
        )

    img_matches = list(_IMG_TAG_RE.finditer(text))
    if img_matches:
        images_list: List[Dict[str, Any]] = []
        for match in img_matches:
            src = match.group(1) or match.group(2)
            if src.startswith("data:image/"):
                images_list.append({"data_uri": src})
            else:
                flow_m = _FLOW_CONTENT_URL_RE.search(src)
                images_list.append({"url": src, **({"media_id": flow_m.group(2)} if flow_m else {})})
        first = images_list[0]
        return ExtractedMedia(
            kind="image",
            url=first.get("url"),
            data_uri=first.get("data_uri"),
            media_id=first.get("media_id"),
            raw_text=text,
            uploaded_media=uploaded,
            images=images_list,
        )

    data_match = _DATA_IMAGE_URI_RE.search(text)
    if data_match:
        return ExtractedMedia(
            kind="image",
            data_uri=data_match.group(0),
            raw_text=text,
            uploaded_media=uploaded,
        )

    tmp_match = _TMP_MEDIA_RE.search(text)
    if tmp_match:
        url = tmp_match.group(1)
        kind = "video" if url.lower().endswith((".mp4", ".webm")) else "image"
        return ExtractedMedia(kind=kind, url=url, raw_text=text, uploaded_media=uploaded)

    return None


def _merge_envelope_images(extracted: ExtractedMedia, env_images: List[Any]) -> None:
    """Merge per-image media_ids/urls from ``gflow_media.images`` into ``extracted.images``."""
    if not env_images:
        return
    if not extracted.images and (extracted.url or extracted.data_uri):
        extracted.images = [{
            **({"url": extracted.url} if extracted.url else {}),
            **({"data_uri": extracted.data_uri} if extracted.data_uri else {}),
            **({"media_id": extracted.media_id} if extracted.media_id else {}),
        }]
    for idx, entry in enumerate(env_images):
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("media_id") or "").strip() or None
        url = str(entry.get("url") or "").strip() or None
        if idx < len(extracted.images):
            if mid and not extracted.images[idx].get("media_id"):
                extracted.images[idx]["media_id"] = mid
            if url and not extracted.images[idx].get("url") and not extracted.images[idx].get("data_uri"):
                extracted.images[idx]["url"] = url
        elif url:
            extracted.images.append({"url": url, **({"media_id": mid} if mid else {})})


class CPAClient:
    """Async client communicating with EasyCPA over HTTP + OpenAI SSE."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.settings = settings
        self._transport = transport

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.settings.cpa_api_key:
            headers["Authorization"] = f"Bearer {self.settings.cpa_api_key}"
        return headers

    def _client(self, timeout: Optional[float] = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.settings.cpa_base_url,
            headers=self._headers(),
            timeout=timeout or self.settings.request_timeout_seconds,
            transport=self._transport,
        )

    def _management_headers(self) -> Dict[str, str]:
        mgmt_key = (self.settings.cpa_management_key or "").strip()
        if not mgmt_key:
            raise CPAManagementError(
                "management_key_missing",
                "CPA Management Key is not configured in mcp-gflow. Set EASYCPA_MANAGEMENT_KEY "
                "or GFLOW_CPA_MANAGEMENT_KEY in the MCP server environment (see GFlow Console -> MCP & Agent).",
                401,
            )
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {mgmt_key}",
        }

    async def _management_request(
        self,
        method: str,
        subpath: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: float = 60.0,
    ) -> Dict[str, Any]:
        headers = self._management_headers()
        path = f"/v0/management/plugins/gflow/api/{subpath.lstrip('/')}"
        async with httpx.AsyncClient(
            base_url=self.settings.cpa_base_url,
            headers=headers,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            resp = await client.request(method, path, json=json_body)

        try:
            payload = resp.json() if resp.content else {}
        except Exception:
            payload = {}

        if resp.status_code in (401, 403):
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict) and err.get("code") == "gflow_session_expired":
                raise CPAManagementError(
                    "gflow_session_expired",
                    str(err.get("message") or "GFlow account session expired"),
                    resp.status_code,
                )
            raise CPAManagementError(
                "management_auth_failed",
                f"EasyCPA management authentication failed (HTTP {resp.status_code}). "
                "Verify EASYCPA_MANAGEMENT_KEY.",
                resp.status_code,
            )

        if resp.status_code >= 400:
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                code = str(err.get("code") or f"http_{resp.status_code}")
                msg = str(err.get("message") or resp.text or f"HTTP {resp.status_code}")
            elif isinstance(err, str):
                code = f"http_{resp.status_code}"
                msg = err
            else:
                code = f"http_{resp.status_code}"
                msg = resp.text or f"Management request failed (HTTP {resp.status_code})"
            raise CPAManagementError(code, msg, resp.status_code)

        return payload if isinstance(payload, dict) else {"result": payload}

    async def management_status(self) -> Dict[str, Any]:
        """Call ``GET /v0/management/plugins/gflow/api/status``."""
        return await self._management_request("GET", "status", timeout=30.0)

    async def list_accounts(self) -> Dict[str, Any]:
        """Call ``GET /v0/management/plugins/gflow/api/tokens``."""
        return await self._management_request("GET", "tokens", timeout=30.0)

    async def refresh_account_credits(self, token_id: int) -> Dict[str, Any]:
        """Call ``POST /v0/management/plugins/gflow/api/refresh`` for one account."""
        return await self._management_request(
            "POST",
            "refresh",
            json_body={"token_id": int(token_id)},
            timeout=120.0,
        )

    async def set_account_enabled(self, token_id: int, enabled: bool) -> Dict[str, Any]:
        """Call ``PUT /v0/management/plugins/gflow/api/tokens`` to enable or disable an account."""
        return await self._management_request(
            "PUT",
            "tokens",
            json_body={"token_id": int(token_id), "enabled": bool(enabled)},
            timeout=30.0,
        )

    async def list_models(self) -> List[Dict[str, Any]]:
        """Call ``GET /v1/models`` and return registered model entries."""
        async with self._client(timeout=30.0) as client:
            resp = await client.get("/v1/models")
            resp.raise_for_status()
            payload = resp.json()
        return list(payload.get("data") or [])

    async def control(self, op: str, **fields: Any) -> Dict[str, Any]:
        """Execute a ``gflow-project-control`` operation for the configured workspace."""
        command: Dict[str, Any] = {
            "version": 1,
            "op": op,
            "workspaceId": fields.pop("workspaceId", None) or self.settings.workspace_id,
        }
        command.update({k: v for k, v in fields.items() if v is not None})
        body = {
            "model": "gflow-project-control",
            "stream": False,
            "messages": [{"role": "user", "content": json.dumps(command, ensure_ascii=False)}],
        }
        async with self._client(timeout=60.0) as client:
            resp = await client.post("/v1/chat/completions", json=body)
            resp.raise_for_status()
            envelope = resp.json()

        choices = envelope.get("choices") or []
        content = ""
        if choices:
            content = str(((choices[0] or {}).get("message") or {}).get("content") or "")
        try:
            parsed = json.loads(content)
        except Exception as exc:
            raise CPAControlError("invalid_control_response", f"Non-JSON control reply: {content[:200]}") from exc
        if isinstance(parsed, dict) and parsed.get("error"):
            err = parsed["error"]
            raise CPAControlError(
                str(err.get("code") or "control_error"),
                str(err.get("message") or "Project control error"),
                int(err.get("status_code") or 400),
            )
        return parsed

    async def resolve_binding_fields(self, bound_project_id: Optional[str]) -> Dict[str, str]:
        """Resolve local project UUID into ``gflow_*`` request fields via ``projects.get``."""
        if not bound_project_id:
            return {}
        data = await self.control("projects.get", projectId=bound_project_id)
        project = data.get("project") or {}
        flow_project_id = str(project.get("flowProjectId") or "").strip()
        instance_id = str(project.get("instanceId") or data.get("instanceId") or "").strip()
        workspace_id = str(data.get("workspaceId") or self.settings.workspace_id).strip()
        if not flow_project_id or not instance_id:
            raise CPAControlError(
                "project_not_ready",
                f"Bound project {bound_project_id} has state={project.get('state')} and no flowProjectId",
                409,
            )
        return {
            "gflow_workspace_id": workspace_id,
            "gflow_project_id": flow_project_id,
            "gflow_instance_id": instance_id,
        }

    def build_generation_payload(
        self,
        *,
        model: str,
        prompt: str,
        stream: bool,
        image_paths: Sequence[str] = (),
        media_ids: Sequence[str] = (),
        start_media_id: Optional[str] = None,
        end_media_id: Optional[str] = None,
        aspect_ratio: Optional[str] = None,
        duration: Optional[int] = None,
        resolution: Optional[str] = None,
        video_mode: Optional[str] = None,
        image_size: Optional[str] = None,
        thinking_level: Optional[str] = None,
        count: Optional[int] = None,
        video_media_id: Optional[str] = None,
        binding_fields: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Construct the OpenAI chat completion request body understood by gflow."""
        parts: List[Dict[str, Any]] = []
        if prompt:
            parts.append({"type": "text", "text": prompt})
        for path in image_paths:
            parts.append({"type": "image_url", "image_url": {"url": encode_image_data_uri(path)}})
        if not parts:
            parts.append({"type": "text", "text": ""})

        payload: Dict[str, Any] = {
            "model": model,
            "stream": stream,
            "messages": [{"role": "user", "content": parts}],
        }
        if media_ids:
            payload["media_ids"] = [str(m).strip() for m in media_ids if str(m).strip()]
        if start_media_id:
            payload["start_media_id"] = str(start_media_id).strip()
        if end_media_id:
            payload["end_media_id"] = str(end_media_id).strip()
        if aspect_ratio:
            payload["aspect_ratio"] = aspect_ratio
        if duration is not None:
            payload["duration"] = int(duration)
        if resolution:
            payload["resolution"] = resolution
        if video_mode and video_mode != "auto":
            payload["video_mode"] = video_mode
        if image_size:
            payload["image_size"] = image_size
        if thinking_level:
            payload["thinking_level"] = thinking_level
        if count is not None and int(count) > 1:
            payload["count"] = int(count)
        if video_media_id:
            payload["video_media_id"] = video_media_id
        if binding_fields:
            payload.update(binding_fields)
        return payload

    async def execute_completion(
        self,
        payload: Dict[str, Any],
        *,
        on_progress: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> ExtractedMedia:
        """Execute a streaming or non-streaming chat completion and extract final media."""
        stream = bool(payload.get("stream", False))
        if not stream:
            async with self._client() as client:
                resp = await client.post("/v1/chat/completions", json=payload)
                if resp.status_code >= 400:
                    self._raise_http_error(resp)
                data = resp.json()
            return self._extract_from_nonstream(data)

        collected_text: List[str] = []
        last_media_env: Dict[str, Any] = {}
        last_upscale_env: Dict[str, Any] = {}

        async with self._client() as client:
            async with client.stream("POST", "/v1/chat/completions", json=payload) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    self._raise_http_error(resp)
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped or not stripped.startswith("data:"):
                        continue
                    raw_data = stripped[5:].strip()
                    if raw_data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw_data)
                    except Exception:
                        continue
                    if isinstance(chunk, dict) and chunk.get("error"):
                        err = chunk["error"]
                        raise CPAGenerationError(
                            str(err.get("code") or err.get("type") or "generation_error"),
                            str(err.get("message") or json.dumps(err)),
                            int(err.get("status_code") or 500),
                        )
                    if isinstance(chunk, dict) and chunk.get("gflow_progress") and on_progress:
                        await on_progress(chunk["gflow_progress"])
                    if isinstance(chunk, dict) and isinstance(chunk.get("gflow_media"), dict):
                        last_media_env = chunk["gflow_media"]
                    if isinstance(chunk, dict) and isinstance(chunk.get("gflow_upscale"), dict):
                        last_upscale_env = chunk["gflow_upscale"]
                    for choice in chunk.get("choices") or []:
                        delta = (choice or {}).get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            collected_text.append(str(piece))

        full_text = "".join(collected_text)
        extracted = extract_media_from_text(full_text)
        if not extracted and last_media_env.get("video_url"):
            extracted = ExtractedMedia(
                kind=str(last_media_env.get("type") or "video"),
                url=last_media_env.get("video_url"),
                media_id=last_media_env.get("media_id"),
                project_id=last_media_env.get("project_id"),
                raw_text=full_text,
            )
        if not extracted and last_upscale_env.get("url"):
            extracted = ExtractedMedia(
                kind="video",
                url=last_upscale_env.get("url"),
                media_id=last_upscale_env.get("media_name") or last_upscale_env.get("video_media_id"),
                source_media_id=last_upscale_env.get("video_media_id"),
                raw_text=full_text,
            )
        if not extracted:
            raise CPAGenerationError(
                "no_media_returned",
                f"Stream completed without media output (tail: {full_text[-240:]})",
                502,
            )
        if last_media_env:
            extracted.media_id = extracted.media_id or last_media_env.get("media_id")
            extracted.project_id = extracted.project_id or last_media_env.get("project_id")
            if not extracted.uploaded_media and isinstance(last_media_env.get("uploaded_media"), list):
                extracted.uploaded_media = [
                    entry for entry in last_media_env["uploaded_media"] if isinstance(entry, dict)
                ]
            if isinstance(last_media_env.get("images"), list):
                _merge_envelope_images(extracted, last_media_env["images"])
        if last_upscale_env:
            extracted.media_id = (
                last_upscale_env.get("media_name")
                or extracted.media_id
                or last_upscale_env.get("video_media_id")
            )
            extracted.source_media_id = (
                extracted.source_media_id or last_upscale_env.get("video_media_id")
            )
        return extracted

    @staticmethod
    def _raise_http_error(resp: httpx.Response) -> None:
        text = resp.text
        try:
            body = resp.json()
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                raise CPAGenerationError(
                    str(err.get("code") or err.get("type") or f"http_{resp.status_code}"),
                    str(err.get("message") or text),
                    int(err.get("status_code") or resp.status_code),
                )
        except CPAGenerationError:
            raise
        except Exception:
            pass
        raise CPAGenerationError(f"http_{resp.status_code}", text[:400], resp.status_code)

    @staticmethod
    def _extract_from_nonstream(data: Dict[str, Any]) -> ExtractedMedia:
        if data.get("error"):
            err = data["error"]
            raise CPAGenerationError(
                str(err.get("code") or err.get("type") or "generation_error"),
                str(err.get("message") or json.dumps(err)),
                int(err.get("status_code") or 500),
            )
        choices = data.get("choices") or []
        content = ""
        if choices:
            content = str(((choices[0] or {}).get("message") or {}).get("content") or "")
        extracted = extract_media_from_text(content)
        media_env = data.get("gflow_media") if isinstance(data.get("gflow_media"), dict) else {}
        upscale_env = data.get("gflow_upscale") if isinstance(data.get("gflow_upscale"), dict) else {}
        if not extracted and media_env.get("video_url"):
            extracted = ExtractedMedia(
                kind=str(media_env.get("type") or "video"),
                url=media_env.get("video_url"),
                media_id=media_env.get("media_id"),
                project_id=media_env.get("project_id"),
                raw_text=content,
            )
        if not extracted and upscale_env.get("url"):
            extracted = ExtractedMedia(
                kind="video",
                url=upscale_env.get("url"),
                media_id=upscale_env.get("media_name") or upscale_env.get("video_media_id"),
                source_media_id=upscale_env.get("video_media_id"),
                raw_text=content,
            )
        if not extracted:
            raise CPAGenerationError(
                "no_media_returned",
                f"Completion returned no media (content: {content[:240]})",
                502,
            )
        if media_env:
            extracted.media_id = extracted.media_id or media_env.get("media_id")
            extracted.project_id = extracted.project_id or media_env.get("project_id")
            if not extracted.uploaded_media and isinstance(media_env.get("uploaded_media"), list):
                extracted.uploaded_media = [
                    entry for entry in media_env["uploaded_media"] if isinstance(entry, dict)
                ]
            if isinstance(media_env.get("images"), list):
                _merge_envelope_images(extracted, media_env["images"])
        if upscale_env:
            extracted.media_id = (
                upscale_env.get("media_name")
                or extracted.media_id
                or upscale_env.get("video_media_id")
            )
            extracted.source_media_id = (
                extracted.source_media_id or upscale_env.get("video_media_id")
            )
        return extracted

    async def save_extracted_media(
        self,
        media: ExtractedMedia,
        *,
        default_stem: str,
        save_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist extracted media bytes to disk without altering pixels or C2PA metadata."""
        if media.data_uri:
            match = _DATA_IMAGE_URI_RE.match(media.data_uri)
            if not match:
                raise ValueError("Invalid data:image URI returned by generator")
            mime, b64 = match.group(1), match.group(2)
            raw = base64.b64decode(b64)
            target = resolve_download_target(
                output_dir=self.settings.output_dir,
                default_stem=default_stem,
                url="",
                content_type=mime,
                save_path=save_path,
                fallback_ext=".png",
            )
            target.write_bytes(raw)
            return {
                "path": str(target),
                "byte_size": len(raw),
                "sha256": sha256_file(target),
                "remote_url": None,
            }

        if not media.url:
            raise ValueError("Extracted media has neither url nor data_uri")
        return await self.download_asset(
            media.url,
            default_stem=default_stem,
            save_path=save_path,
            fallback_ext=".mp4" if media.kind == "video" else ".png",
        )

    async def save_extracted_images(
        self,
        media: ExtractedMedia,
        *,
        default_stem_prefix: str,
        save_path: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Persist 1 or more extracted images to disk, pairing each with its media_id."""
        items = list(media.images or [])
        if not items:
            items = [{
                "url": media.url,
                "data_uri": media.data_uri,
                "media_id": media.media_id,
            }]
        if len(items) == 1:
            single = items[0]
            saved = await self.save_extracted_media(
                ExtractedMedia(
                    kind="image",
                    url=single.get("url"),
                    data_uri=single.get("data_uri"),
                    media_id=single.get("media_id") or media.media_id,
                ),
                default_stem=default_stem_prefix,
                save_path=save_path,
            )
            return [{"media_id": single.get("media_id") or media.media_id, **saved}]

        results: List[Dict[str, Any]] = []
        base_target = Path(save_path).expanduser().resolve() if save_path else None
        for idx, item in enumerate(items, 1):
            mid = item.get("media_id") or (media.media_id if idx == 1 else None)
            stem = f"img-{mid}" if mid else f"{default_stem_prefix}-{idx}"
            item_save_path: Optional[str] = None
            if base_target is not None:
                if base_target.suffix:
                    item_save_path = str(base_target.with_name(f"{base_target.stem}-{idx}{base_target.suffix}"))
                else:
                    item_save_path = str(base_target / f"{stem}.png")
            saved = await self.save_extracted_media(
                ExtractedMedia(
                    kind="image",
                    url=item.get("url"),
                    data_uri=item.get("data_uri"),
                    media_id=mid,
                ),
                default_stem=stem,
                save_path=item_save_path,
            )
            results.append({"media_id": mid, **saved})
        return results

    async def download_asset(
        self,
        url: str,
        *,
        default_stem: Optional[str] = None,
        save_path: Optional[str] = None,
        fallback_ext: str = ".bin",
    ) -> Dict[str, Any]:
        """Download a remote or CPA `/tmp/...` asset raw-byte-for-byte (preserves C2PA/SynthID)."""
        clean_url = url.strip()
        stem = default_stem or f"asset-{uuid.uuid4().hex[:10]}"
        is_relative = clean_url.startswith("/")

        client_kwargs: Dict[str, Any] = {
            "headers": self._headers() if is_relative else {},
            "timeout": self.settings.download_timeout_seconds,
            "follow_redirects": True,
        }
        if is_relative:
            client_kwargs["base_url"] = self.settings.cpa_base_url
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
        elif self._transport is not None and clean_url.startswith("https://flow-content.google/"):
            # Allow test transports to intercept absolute flow-content URLs when explicitly injected.
            client_kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream("GET", clean_url) as resp:
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "")
                target = resolve_download_target(
                    output_dir=self.settings.output_dir,
                    default_stem=stem,
                    url=clean_url,
                    content_type=content_type,
                    save_path=save_path,
                    fallback_ext=fallback_ext,
                )
                with target.open("wb") as handle:
                    async for chunk in resp.aiter_bytes():
                        handle.write(chunk)

        return {
            "path": str(target),
            "byte_size": target.stat().st_size,
            "sha256": sha256_file(target),
            "remote_url": clean_url,
        }
