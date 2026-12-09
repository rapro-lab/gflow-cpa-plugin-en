"""GFlow 模型名适配；网络和生成调用使用未修改的 flow2api 源码。"""
import re
from typing import Any, Dict, Optional, Tuple
from src.core.model_resolver import (
    ASPECT_RATIO_MAP, OPENAI_IMAGE_SIZE_RE,
    _infer_aspect_ratio_from_images,
    resolve_model_name as _resolve_upstream_model,
)
from src.core.logger import debug_logger
from src.services.generation_handler import MODEL_CONFIG
from flow_adapter_2026 import (
    ALL_IMAGE_SLUGS,
    IMAGE_ASPECT_TO_SLUG,
    IMAGE_SLUG_TO_FLOAT,
    OMNI_12_MAX_DURATION,
    OMNI_12_MIN_DURATION,
    normalize_video_mode,
    normalize_video_resolution,
    register_modern_models,
)

register_modern_models(MODEL_CONFIG)

VIDEO_MODERN_BASES = {
    "omni-1.2-flash", "omni-1.1-flash", "veo-3.1-fast", "veo-3.1-lite", "veo-3.1-quality",
}

def _normalize_duration(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        val = int(round(value))
        return val if val > 0 else None
    if isinstance(value, str):
        val_str = (
            value.lower()
            .replace("seconds", "")
            .replace("second", "")
            .replace("sec", "")
            .replace("s", "")
            .replace("秒", "")
            .strip()
        )
        try:
            val = int(round(float(val_str)))
            return val if val > 0 else None
        except ValueError:
            return None
    return None

def _extract_video_params(request) -> Tuple[Optional[str], Optional[int]]:
    """从请求中提取视频 aspectRatio 和 duration 参数。"""
    aspect_ratio: Optional[str] = None
    duration: Optional[int] = None

    if request is None:
        return aspect_ratio, duration

    def _read_val(obj: Any, *keys: str) -> Any:
        if obj is None:
            return None
        if isinstance(obj, dict):
            for k in keys:
                if k in obj and obj[k] is not None:
                    return obj[k]
            return None
        for k in keys:
            if hasattr(obj, k):
                v = getattr(obj, k, None)
                if v is not None:
                    return v
        extra = getattr(obj, "__pydantic_extra__", None) or {}
        for k in keys:
            if k in extra and extra[k] is not None:
                return extra[k]
        return None

    # 1. 直接从 request 顶层读取
    duration = _normalize_duration(
        _read_val(request, "duration", "durationSeconds", "duration_seconds", "seconds")
    )
    aspect_raw = _read_val(
        request, "aspectRatio", "aspect_ratio", "orientation", "aspect"
    )

    # 2. 从 generationConfig 读取
    gen_config = getattr(request, "generationConfig", None)
    if gen_config is not None:
        if duration is None:
            duration = _normalize_duration(
                _read_val(gen_config, "duration", "durationSeconds", "duration_seconds", "seconds")
            )
        video_config = _read_val(gen_config, "videoConfig", "video_config")
        if video_config is not None:
            if duration is None:
                duration = _normalize_duration(
                    _read_val(video_config, "duration", "durationSeconds", "duration_seconds", "seconds")
                )
            if aspect_raw is None:
                aspect_raw = _read_val(video_config, "aspectRatio", "aspect_ratio", "orientation", "aspect")
        if aspect_raw is None:
            aspect_raw = _read_val(gen_config, "aspectRatio", "aspect_ratio", "orientation", "aspect")

    # 3. 从 extra 或 extra_body 读取
    extra = getattr(request, "__pydantic_extra__", None) or {}
    if duration is None:
        duration = _normalize_duration(
            _read_val(extra, "duration", "durationSeconds", "duration_seconds", "seconds")
        )
    if aspect_raw is None:
        aspect_raw = _read_val(extra, "aspectRatio", "aspect_ratio", "orientation", "aspect")

    extra_body = extra.get("extra_body") or extra.get("extraBody") or {}
    if isinstance(extra_body, dict):
        if duration is None:
            duration = _normalize_duration(
                _read_val(extra_body, "duration", "durationSeconds", "duration_seconds", "seconds")
            )
        eb_vid = extra_body.get("videoConfig") or extra_body.get("video_config") or {}
        eb_gen = extra_body.get("generationConfig") or extra_body.get("generation_config") or {}
        if duration is None:
            duration = _normalize_duration(
                _read_val(eb_vid, "duration", "durationSeconds", "duration_seconds", "seconds")
            )
        if duration is None:
            duration = _normalize_duration(
                _read_val(eb_gen, "duration", "durationSeconds", "duration_seconds", "seconds")
            )
        if aspect_raw is None:
            aspect_raw = _read_val(eb_vid, "aspectRatio", "aspect_ratio", "orientation", "aspect")
        if aspect_raw is None:
            aspect_raw = _read_val(eb_gen, "aspectRatio", "aspect_ratio", "orientation", "aspect")

    # 4. 从 OpenAI size 尺寸推断视频方向
    if aspect_raw is None:
        sz = _read_val(request, "size") or _read_val(extra, "size")
        if isinstance(sz, str):
            m = OPENAI_IMAGE_SIZE_RE.match(sz.strip())
            if m:
                w, h = int(m.group("w")), int(m.group("h"))
                aspect_raw = "portrait" if h > w else "landscape"

    # 归一化 aspect_ratio
    if aspect_raw:
        ar_str = str(aspect_raw).lower().strip()
        if ar_str in ("9:16", "9-16", "portrait"):
            aspect_ratio = "portrait"
        elif ar_str in ("16:9", "16-9", "landscape"):
            aspect_ratio = "landscape"
        else:
            mapped = ASPECT_RATIO_MAP.get(ar_str)
            if mapped in ("landscape", "portrait"):
                aspect_ratio = mapped
            else:
                aspect_ratio = None

    return aspect_ratio, duration

def normalize_model_alias(m: str) -> str:
    """统一模型前缀与比例后缀，例如 gflow-nano-banana-* -> gemini-*，-16-9 -> -landscape。"""
    if m.startswith("gflow-"):
        m = m[len("gflow-"):]
    prefixes = [
        ("nano-banana-2-lite", "gemini-3.1-flash-lite-image"),
        ("nano-banana-2.0-lite", "gemini-3.1-flash-lite-image"),
        ("nano-banana-pro", "gemini-3.0-pro-image"),
        ("nano-banana-2.1", "gemini-3.1-flash-image"),
        ("nano-banana-3", "nano-banana-3"),
        ("nano-banana", "gemini-3.1-flash-image"),
    ]
    for nb, gem in prefixes:
        if m == nb or m.startswith(nb + "-"):
            m = gem + m[len(nb):]
            break

    ratios = [
        ("-21-9", "-ultrawide"),
        ("-21:9", "-ultrawide"),
        ("-16-9", "-landscape"),
        ("-16:9", "-landscape"),
        ("-9-16", "-portrait"),
        ("-9:16", "-portrait"),
        ("-1-1", "-square"),
        ("-1:1", "-square"),
        ("-4-3", "-four-three"),
        ("-4:3", "-four-three"),
        ("-3-4", "-three-four"),
        ("-3:4", "-three-four"),
        ("-3-2", "-three-two"),
        ("-3:2", "-three-two"),
        ("-2-3", "-two-three"),
        ("-2:3", "-two-three"),
        ("-4-5", "-four-five"),
        ("-4:5", "-four-five"),
        ("-5-4", "-five-four"),
        ("-5:4", "-five-four"),
        ("-4-1", "-four-one"),
        ("-4:1", "-four-one"),
        ("-1-4", "-one-four"),
        ("-1:4", "-one-four"),
        ("-8-1", "-eight-one"),
        ("-8:1", "-eight-one"),
        ("-1-8", "-one-eight"),
        ("-1:8", "-one-eight"),
    ]
    for r_num, r_name in ratios:
        if r_num in m:
            m = m.replace(r_num, r_name)
    return m


def _normalize_modern_image_aspect(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    raw = val.strip().lower()
    if not raw:
        return None
    return IMAGE_ASPECT_TO_SLUG.get(raw)


def _normalize_modern_image_size(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    raw = val.strip().lower()
    if raw in {"1k", "2k", "4k"}:
        return raw
    return None


def _extract_modern_image_params(request: Any) -> Tuple[Optional[str], Optional[str]]:
    """Extract extended 14-aspect ratios and imageSize from request/generationConfig/extra."""
    aspect_slug: Optional[str] = None
    image_size: Optional[str] = None
    if request is None:
        return None, None

    def _read_obj(obj: Any, *keys: str) -> Any:
        if obj is None:
            return None
        if isinstance(obj, dict):
            for k in keys:
                if obj.get(k) is not None:
                    return obj.get(k)
            return None
        for k in keys:
            v = getattr(obj, k, None)
            if v is not None:
                return v
        extra = getattr(obj, "__pydantic_extra__", None) or {}
        for k in keys:
            if extra.get(k) is not None:
                return extra.get(k)
        return None

    extra = getattr(request, "__pydantic_extra__", None) or {}
    extra_body = _read_obj(request, "extra_body", "extraBody") or {}
    gen = _read_obj(request, "generationConfig", "generation_config") or (
        _read_obj(extra_body, "generationConfig", "generation_config")
        if isinstance(extra_body, dict)
        else {}
    )
    img_cfg = _read_obj(gen, "imageConfig", "image_config") if gen else None
    quality_map = {"low": None, "standard": None, "medium": "2k", "high": "4k", "hd": "4k", "ultra": "4k"}

    for source in (img_cfg, gen, request, extra, extra_body):
        if source is None:
            continue
        if aspect_slug is None:
            aspect_slug = _normalize_modern_image_aspect(
                _read_obj(source, "aspectRatio", "aspect_ratio", "aspect")
            )
        if aspect_slug is None:
            sz = _read_obj(source, "size")
            if isinstance(sz, str):
                m = OPENAI_IMAGE_SIZE_RE.match(sz.strip())
                if m:
                    w, h = int(m.group("w")), int(m.group("h"))
                    if w > 0 and h > 0:
                        ratio = w / h
                        aspect_slug = min(
                            IMAGE_SLUG_TO_FLOAT.items(),
                            key=lambda item: abs(ratio - item[1]),
                        )[0]
        if image_size is None:
            image_size = _normalize_modern_image_size(
                _read_obj(source, "imageSize", "image_size")
            )
        if image_size is None:
            q = _read_obj(source, "quality")
            if isinstance(q, str):
                image_size = quality_map.get(q.strip().lower())
    return aspect_slug, image_size


def _extract_explicit_video_mode_and_res(request, raw_model: str) -> Tuple[Optional[str], Optional[str]]:
    res = None
    mode = None
    if request is not None:
        for obj in (
            request,
            getattr(request, "generationConfig", None),
            getattr(request, "__pydantic_extra__", None) or {},
        ):
            if obj is None:
                continue
            getter = (lambda k: obj.get(k)) if isinstance(obj, dict) else (lambda k: getattr(obj, k, None))
            if mode is None:
                for key in ("video_mode", "videoMode", "gflow_video_mode", "mode"):
                    val = getter(key)
                    if val is not None:
                        mode = normalize_video_mode(val)
                        break
            if res is None:
                for key in ("resolution", "video_resolution", "videoResolution"):
                    val = getter(key)
                    if val is not None:
                        res = normalize_video_resolution(val, raw_model)
                        break
            extra_body = getter("extra_body") or getter("extraBody")
            if isinstance(extra_body, dict):
                if mode is None:
                    for key in ("video_mode", "videoMode", "gflow_video_mode", "mode"):
                        if extra_body.get(key) is not None:
                            mode = normalize_video_mode(extra_body.get(key))
                            break
                if res is None:
                    for key in ("resolution", "video_resolution", "videoResolution"):
                        if extra_body.get(key) is not None:
                            res = normalize_video_resolution(extra_body.get(key), raw_model)
                            break
    if res is None:
        res = normalize_video_resolution(None, raw_model)
    return mode, res


def resolve_model_name(model: str, request=None, model_config=None, images=None) -> str:
    """先转换插件别名；图片和标准模型交由原版解析，保留视频秒数/参考图映射。"""
    raw_model = model
    model = normalize_model_alias(model)
    video_mode, explicit_res = _extract_explicit_video_mode_and_res(request, raw_model)

    # Allow bare omni-1.2-flash-360p alias to auto-dispatch just like omni-1.2-flash.
    base_model = "omni-1.2-flash" if model == "omni-1.2-flash-360p" else model

    if base_model in VIDEO_MODERN_BASES:
        aspect_ratio, duration = (
            _extract_video_params(request) if request else (None, None)
        )

        if not aspect_ratio:
            aspect_ratio = _infer_aspect_ratio_from_images(images, video_mode=True)

        if not aspect_ratio or aspect_ratio not in ("landscape", "portrait"):
            aspect_ratio = "landscape"

        if base_model == "omni-1.2-flash":
            if duration is None:
                duration = 8
            duration = max(OMNI_12_MIN_DURATION, min(OMNI_12_MAX_DURATION, int(duration)))
            res_suffix = "-360p" if explicit_res == "360p" else ""
            resolved = f"omni-1.2-flash-{duration}s-{aspect_ratio}{res_suffix}"
        elif base_model == "omni-1.1-flash":
            allowed_durations = [4, 6, 8, 10]
            duration = min(allowed_durations, key=lambda x: abs(x - duration)) if duration else 8
            resolved = f"omni-1.1-flash-{duration}s-{aspect_ratio}"
        else:
            allowed_durations = [4, 6, 8]
            duration = min(allowed_durations, key=lambda x: abs(x - duration)) if duration else 8
            has_images = bool(images)
            if has_images and video_mode is None:
                if base_model == "veo-3.1-quality":
                    resolved = f"veo-3.1-quality-i2v-{duration}s-{aspect_ratio}" if duration in (4, 6) else f"veo-3.1-quality-8s-{aspect_ratio}"
                else:
                    family = "fast" if "fast" in base_model else "lite"
                    resolved = f"veo-3.1-{family}-i2v-{duration}s-{aspect_ratio}" if duration in (4, 6) else f"veo-3.1-{family}-r2v-8s-{aspect_ratio}"
            else:
                resolved = f"{base_model}-{duration}s-{aspect_ratio}"

        if model_config and resolved in model_config:
            debug_logger.log_info(
                f"[MODEL_RESOLVER] video model auto-mapped: {model} -> {resolved} "
                f"(duration={duration}s, aspect={aspect_ratio}, res={explicit_res or '720p'}, mode={video_mode or 'auto'})"
            )
            return resolved

        debug_logger.log_warning(
            f"[MODEL_RESOLVER] video model {model} mapping failed (target={resolved}), using the original model name"
        )
        return model
    if model == "nano-banana-3" or model == "gemini-3.1-flash-image":
        aspect_slug, image_size = _extract_modern_image_params(request)
        if model == "nano-banana-3" or (aspect_slug and aspect_slug in ALL_IMAGE_SLUGS and aspect_slug not in {"landscape", "portrait", "square", "four-three", "three-four"}):
            if not aspect_slug:
                aspect_slug = _infer_aspect_ratio_from_images(images) or "landscape"
            resolved = f"{model}-{aspect_slug}"
            if image_size and image_size != "1k":
                candidate = f"{resolved}-{image_size}"
                if not model_config or candidate in model_config:
                    resolved = candidate
            if not model_config or resolved in model_config:
                debug_logger.log_info(
                    f"[MODEL_RESOLVER] modern image model mapped: {model} -> {resolved} "
                    f"(aspect={aspect_slug}, imageSize={image_size or 'default'})"
                )
                return resolved

    return _resolve_upstream_model(
        model, request=request, model_config=model_config, images=images,
    )
