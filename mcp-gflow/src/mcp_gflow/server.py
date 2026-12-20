"""FastMCP server exposing Google Flow tools via EasyCPA."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional
import uuid

from mcp.server.fastmcp import FastMCP

from .config import Settings
from .cpa_client import (
    CPAClient,
    CPAError,
    CPAManagementError,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_VIDEO_MODEL,
    UPSCALE_MODEL_MAP,
    normalize_aspect,
    normalize_image_count,
    normalize_thinking_level,
    validate_image_request,
    validate_video_request,
)
from .jobs import JobStore, TERMINAL_STATUSES
from .media_tools import (
    extract_qa_frames,
    ffmpeg_binaries,
    normalize_flow_image_aspect,
    sha256_file,
)


class GFlowRuntime:
    """Application service backing all mcp-gflow MCP tools and async job tasks."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        client: Optional[CPAClient] = None,
        jobs: Optional[JobStore] = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.client = client or CPAClient(self.settings)
        self.jobs = jobs or JobStore(self.settings.db_path)
        self.jobs.mark_interrupted_on_startup()
        self._tasks: Dict[str, asyncio.Task[Any]] = {}

    async def status(self) -> Dict[str, Any]:
        """Check EasyCPA connectivity, loaded models, capabilities, account summary, and ffmpeg binaries."""
        models = await self.client.list_models()
        caps = await self.client.control("capabilities")
        mgmt_configured = bool((self.client.settings.cpa_management_key or "").strip())
        result: Dict[str, Any] = {
            "cpa_base_url": self.settings.cpa_base_url,
            "workspace_id": self.settings.workspace_id,
            "instance_id": caps.get("instanceId"),
            "output_dir": str(self.settings.output_dir),
            "management_configured": mgmt_configured,
            "cpa_models": [
                m.get("id")
                for m in models
                if str(m.get("id") or "").startswith("gflow-")
            ],
            "capabilities": caps.get("models") or [],
            "ffmpeg": ffmpeg_binaries(),
        }
        if mgmt_configured:
            try:
                mgmt = await self.client.management_status()
                result["accounts_summary"] = {
                    "plugin_version": mgmt.get("plugin_version"),
                    "total_tokens": mgmt.get("total_tokens"),
                    "enabled_tokens": mgmt.get("enabled_tokens"),
                    "verified_tokens": mgmt.get("verified_tokens"),
                    "cached_credits": mgmt.get("cached_credits", mgmt.get("total_credits")),
                }
            except CPAManagementError as exc:
                result["management_error"] = {
                    "code": exc.code,
                    "message": str(exc),
                    "status_code": exc.status_code,
                }
        return result

    async def accounts_list(self) -> Dict[str, Any]:
        """List GFlow accounts, cached credits, tiers, and health state via EasyCPA management API."""
        data = await self.client.list_accounts()
        tokens = list(data.get("tokens") or [])
        return {
            "total": data.get("total", len(tokens)),
            "accounts": tokens,
        }

    async def refresh_credits(
        self,
        *,
        token_id: Optional[int] = None,
        auto_enable: bool = False,
    ) -> Dict[str, Any]:
        """Refresh live credits for one or all GFlow accounts and optionally re-enable valid accounts."""
        if token_id is not None:
            res = await self.client.refresh_account_credits(token_id)
            enabled_now = False
            if auto_enable:
                await self.client.set_account_enabled(token_id, True)
                enabled_now = True
            return {
                "token_id": int(token_id),
                "success": True,
                "credits": res.get("credits"),
                "auto_enabled": enabled_now,
                **res,
            }

        listed = await self.client.list_accounts()
        tokens = list(listed.get("tokens") or [])
        outcomes: List[Dict[str, Any]] = []
        refreshed = 0
        enabled_count = 0
        failed = 0

        for tok in tokens:
            tid = int(tok["id"])
            email = tok.get("email")
            was_active = bool(tok.get("is_active"))
            old_credits = tok.get("credits")
            entry: Dict[str, Any] = {
                "token_id": tid,
                "email": email,
                "was_active": was_active,
                "previous_credits": old_credits,
            }
            try:
                res = await self.client.refresh_account_credits(tid)
                refreshed += 1
                entry["success"] = True
                entry["credits"] = res.get("credits")
                if auto_enable and not was_active:
                    try:
                        await self.client.set_account_enabled(tid, True)
                        entry["enabled"] = True
                        entry["is_active"] = True
                        enabled_count += 1
                    except CPAManagementError as exc:
                        entry["enabled"] = False
                        entry["enable_error"] = {"code": exc.code, "message": str(exc)}
                else:
                    entry["is_active"] = was_active
            except CPAManagementError as exc:
                failed += 1
                entry["success"] = False
                entry["is_active"] = was_active
                entry["error"] = {
                    "code": exc.code,
                    "message": str(exc),
                    "status_code": exc.status_code,
                }
            outcomes.append(entry)

        return {
            "total": len(tokens),
            "refreshed": refreshed,
            "enabled": enabled_count,
            "failed": failed,
            "accounts": outcomes,
        }

    async def set_account_enabled(self, *, token_id: int, enabled: bool) -> Dict[str, Any]:
        """Enable or disable a GFlow account by ID via EasyCPA management API."""
        return await self.client.set_account_enabled(token_id, enabled)

    async def capabilities(self) -> Dict[str, Any]:
        """Return live model capability matrix from gflow-project-control."""
        return await self.client.control("capabilities")

    async def project_list(self) -> Dict[str, Any]:
        """List Flow projects pinned to this workspace."""
        return await self.client.control("projects.list")

    async def project_get(
        self,
        *,
        project_id: str,
        flow_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get metadata and allowed model tiers for a bound Flow project."""
        return await self.client.control(
            "projects.get",
            projectId=project_id,
            flowProjectId=flow_project_id,
        )

    async def project_create(
        self,
        *,
        name: str,
        preferred_model: Optional[str] = None,
        project_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create and bind a new Google Flow project in EasyCPA."""
        return await self.client.control(
            "projects.create",
            name=name,
            preferredModel=preferred_model or "gflow-nano-banana-2-lite",
            projectId=project_id or str(uuid.uuid4()),
            operationId=operation_id or str(uuid.uuid4()),
        )

    def _resolve_cached_media_refs(
        self,
        *,
        flow_project_id: Optional[str],
        norm_aspect: str,
        paths: List[str],
        explicit_media_ids: List[str],
        frames_mode: bool,
    ) -> tuple[List[str], List[str], Optional[str], Optional[str], List[str]]:
        """Substitute previously uploaded local files with cached Flow ``media_id``s."""
        if not flow_project_id or not paths:
            return list(paths), list(explicit_media_ids), None, None, []

        img_aspect = normalize_flow_image_aspect(norm_aspect)
        resolved_slots: List[tuple[str, Optional[str]]] = []
        reused_ids: List[str] = []
        for path in paths:
            file_path = Path(path).expanduser().resolve()
            cached_id = None
            if file_path.is_file():
                digest = sha256_file(file_path)
                cached_id = self.jobs.get_cached_media_id(
                    digest, img_aspect, flow_project_id
                )
            if cached_id:
                reused_ids.append(cached_id)
            resolved_slots.append((path, cached_id))

        if frames_mode and not explicit_media_ids and len(resolved_slots) <= 2:
            start_mid = resolved_slots[0][1] if len(resolved_slots) >= 1 else None
            end_mid = resolved_slots[1][1] if len(resolved_slots) == 2 else None
            uncached_paths = [p for p, mid in resolved_slots if not mid]
            return uncached_paths, [], start_mid, end_mid, reused_ids

        uncached_paths = [p for p, mid in resolved_slots if not mid]
        merged_mids = list(explicit_media_ids) + [mid for _, mid in resolved_slots if mid]
        return uncached_paths, merged_mids, None, None, reused_ids

    def _persist_uploaded_media(
        self,
        uploaded_media: List[Dict[str, Any]],
        *,
        norm_aspect: str,
        fallback_project_id: Optional[str],
    ) -> None:
        if not uploaded_media:
            return
        img_aspect = normalize_flow_image_aspect(norm_aspect)
        for item in uploaded_media:
            digest = str(item.get("sha256") or "").strip()
            mid = str(item.get("media_id") or "").strip()
            proj = str(item.get("project_id") or fallback_project_id or "").strip()
            if digest and mid and proj:
                self.jobs.save_cached_media_id(digest, img_aspect, proj, mid)

    async def generate_image(
        self,
        *,
        prompt: str,
        model: str = DEFAULT_IMAGE_MODEL,
        aspect_ratio: str = "9:16",
        image_size: str = "1K",
        thinking_level: Optional[str] = None,
        count: int = 1,
        reference_paths: Optional[List[str]] = None,
        reference_media_ids: Optional[List[str]] = None,
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generate or edit 1-4 image variations and download raw bytes to disk."""
        paths = list(reference_paths or [])
        mids = [str(m).strip() for m in (reference_media_ids or []) if str(m).strip()]
        if len(paths) + len(mids) > 10:
            raise ValueError("Image generation supports at most 10 combined references")

        norm_count = normalize_image_count(count)
        norm_thinking = normalize_thinking_level(thinking_level, model=model)
        norm_aspect = normalize_aspect(aspect_ratio)
        validate_image_request(model=model, aspect_ratio=norm_aspect, count=norm_count)
        binding = await self.client.resolve_binding_fields(bound_project_id)
        flow_proj = binding.get("gflow_project_id")
        uncached_paths, final_mids, _, _, reused_ids = self._resolve_cached_media_refs(
            flow_project_id=flow_proj,
            norm_aspect=norm_aspect,
            paths=paths,
            explicit_media_ids=mids,
            frames_mode=False,
        )
        payload = self.client.build_generation_payload(
            model=model,
            prompt=prompt,
            stream=False,
            image_paths=uncached_paths,
            media_ids=final_mids,
            aspect_ratio=norm_aspect,
            image_size=image_size.upper() if image_size else "1K",
            thinking_level=norm_thinking,
            count=norm_count,
            binding_fields=binding,
        )
        extracted = await self.client.execute_completion(payload)
        self._persist_uploaded_media(
            extracted.uploaded_media,
            norm_aspect=norm_aspect,
            fallback_project_id=flow_proj,
        )
        stem = f"img-{extracted.media_id or uuid.uuid4().hex[:10]}"
        saved_items = await self.client.save_extracted_images(
            extracted, default_stem_prefix=stem, save_path=save_path
        )
        first = saved_items[0]
        return {
            "model": model,
            "aspect_ratio": norm_aspect,
            "image_size": image_size.upper() if image_size else "1K",
            "thinking_level": norm_thinking,
            "count": len(saved_items),
            "media_id": first.get("media_id") or extracted.media_id,
            "project_id": extracted.project_id or flow_proj,
            "reused_media_ids": reused_ids,
            "uploaded_media": extracted.uploaded_media,
            "path": first["path"],
            "byte_size": first["byte_size"],
            "sha256": first["sha256"],
            "remote_url": first.get("remote_url"),
            "images": saved_items,
        }

    async def submit_video(
        self,
        *,
        prompt: str,
        model: str = DEFAULT_VIDEO_MODEL,
        video_mode: str = "auto",
        duration: int = 8,
        resolution: str = "360p",
        aspect_ratio: str = "9:16",
        image_paths: Optional[List[str]] = None,
        media_ids: Optional[List[str]] = None,
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Queue an asynchronous video generation job and return its job_id immediately."""
        paths = list(image_paths or [])
        mids = [str(m).strip() for m in (media_ids or []) if str(m).strip()]
        norm_aspect = normalize_aspect(aspect_ratio)
        norm_res = resolution.strip().lower()
        validate_video_request(
            model=model,
            video_mode=video_mode,
            duration=int(duration),
            resolution=norm_res,
            ref_count=len(paths) + len(mids),
        )
        binding = await self.client.resolve_binding_fields(bound_project_id)
        flow_proj = binding.get("gflow_project_id")
        is_frames_flow = video_mode.lower() == "frames" or (
            video_mode.lower() == "auto"
            and len(paths) in (1, 2)
            and not mids
            and ("omni-1.2" in model.lower() or "veo-3.1-lite" in model.lower())
        )
        uncached_paths, final_mids, start_mid, end_mid, reused_ids = (
            self._resolve_cached_media_refs(
                flow_project_id=flow_proj,
                norm_aspect=norm_aspect,
                paths=paths,
                explicit_media_ids=mids,
                frames_mode=is_frames_flow,
            )
        )
        effective_video_mode = video_mode
        if video_mode.lower() == "auto" and is_frames_flow and (start_mid or end_mid):
            effective_video_mode = "frames"
        payload = self.client.build_generation_payload(
            model=model,
            prompt=prompt,
            stream=True,
            image_paths=uncached_paths,
            media_ids=final_mids,
            start_media_id=start_mid,
            end_media_id=end_mid,
            aspect_ratio=norm_aspect,
            duration=int(duration),
            resolution=norm_res,
            video_mode=effective_video_mode,
            binding_fields=binding,
        )
        job = self.jobs.create_job(
            kind="video",
            model=model,
            prompt=prompt,
            params={
                "video_mode": effective_video_mode,
                "duration": int(duration),
                "resolution": norm_res,
                "aspect_ratio": norm_aspect,
                "ref_paths": paths,
                "media_ids": final_mids,
                "start_media_id": start_mid,
                "end_media_id": end_mid,
                "reused_media_ids": reused_ids,
                "save_path": save_path,
            },
            project_id=flow_proj,
        )
        self._launch_job_task(
            job["job_id"],
            payload=payload,
            default_stem=f"vid-{job['job_id'][:8]}-{norm_res}",
            save_path=save_path,
            norm_aspect=norm_aspect,
            fallback_project_id=flow_proj,
        )
        return job

    async def upscale_video(
        self,
        *,
        video_media_id: str,
        target: str = "720p",
        aspect_ratio: str = "9:16",
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
        wait: bool = False,
        wait_timeout_seconds: int = 180,
    ) -> Dict[str, Any]:
        """Submit a video upscale (`720p` free 360p->720p, `1080p`, or `4k`)."""
        clean_id = str(video_media_id or "").strip()
        if not clean_id:
            raise ValueError("video_media_id is required")
        norm_target = str(target or "720p").strip().lower()
        model = UPSCALE_MODEL_MAP.get(norm_target)
        if not model:
            raise ValueError(
                f"Unsupported upscale target '{target}' (use 720p, 360p_to_720p, 1080p, or 4k)"
            )
        norm_aspect = normalize_aspect(aspect_ratio, allow_auto=True)
        binding = await self.client.resolve_binding_fields(bound_project_id)
        payload = self.client.build_generation_payload(
            model=model,
            prompt="",
            stream=True,
            aspect_ratio=norm_aspect,
            video_media_id=clean_id,
            binding_fields=binding,
        )
        job = self.jobs.create_job(
            kind="upscale",
            model=model,
            params={
                "target": norm_target,
                "aspect_ratio": norm_aspect,
                "save_path": save_path,
            },
            source_media_id=clean_id,
            project_id=binding.get("gflow_project_id"),
        )
        self._launch_job_task(
            job["job_id"],
            payload=payload,
            default_stem=f"upscale-{clean_id[:8]}-{norm_target}",
            save_path=save_path,
            norm_aspect=norm_aspect,
            fallback_project_id=binding.get("gflow_project_id"),
        )
        if wait:
            return await self.wait_job(job["job_id"], timeout_seconds=wait_timeout_seconds)
        return job

    def _launch_job_task(
        self,
        job_id: str,
        *,
        payload: Dict[str, Any],
        default_stem: str,
        save_path: Optional[str],
        norm_aspect: str = "9:16",
        fallback_project_id: Optional[str] = None,
    ) -> None:
        task = asyncio.create_task(
            self._run_streaming_job(
                job_id,
                payload=payload,
                default_stem=default_stem,
                save_path=save_path,
                norm_aspect=norm_aspect,
                fallback_project_id=fallback_project_id,
            )
        )
        self._tasks[job_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(job_id, None))

    async def _run_streaming_job(
        self,
        job_id: str,
        *,
        payload: Dict[str, Any],
        default_stem: str,
        save_path: Optional[str],
        norm_aspect: str = "9:16",
        fallback_project_id: Optional[str] = None,
    ) -> None:
        self.jobs.update_job(job_id, status="running", progress_stage="submitting")

        async def _on_progress(progress: Dict[str, Any]) -> None:
            stage = str(progress.get("stage") or progress.get("status") or "running")
            pct = progress.get("percent")
            self.jobs.update_job(
                job_id,
                status="running",
                progress_stage=stage,
                progress_percent=int(pct) if isinstance(pct, (int, float)) else None,
            )

        try:
            extracted = await self.client.execute_completion(payload, on_progress=_on_progress)
            self._persist_uploaded_media(
                extracted.uploaded_media,
                norm_aspect=norm_aspect,
                fallback_project_id=fallback_project_id,
            )
            self.jobs.update_job(job_id, status="running", progress_stage="downloading")
            saved = await self.client.save_extracted_media(
                extracted,
                default_stem=default_stem,
                save_path=save_path,
            )
            self.jobs.update_job(
                job_id,
                status="completed",
                progress_stage="completed",
                progress_percent=100,
                media_id=extracted.media_id,
                source_media_id=extracted.source_media_id,
                project_id=extracted.project_id or fallback_project_id,
                remote_url=saved.get("remote_url"),
                local_path=saved.get("path"),
                sha256=saved.get("sha256"),
                byte_size=saved.get("byte_size"),
                uploaded_media=extracted.uploaded_media,
            )
        except asyncio.CancelledError:
            self.jobs.update_job(
                job_id,
                status="cancelled",
                progress_stage="cancelled",
                error_code="cancelled",
                error_message="Job cancelled by caller",
            )
            raise
        except CPAError as exc:
            self.jobs.update_job(
                job_id,
                status="failed",
                progress_stage="failed",
                error_code=exc.code,
                error_message=str(exc),
            )
        except Exception as exc:
            self.jobs.update_job(
                job_id,
                status="failed",
                progress_stage="failed",
                error_code=type(exc).__name__,
                error_message=str(exc),
            )

    def get_job(self, job_id: str) -> Dict[str, Any]:
        """Fetch current status and outputs of a job."""
        job = self.jobs.get_job(job_id)
        if not job:
            raise KeyError(f"Unknown job_id: {job_id}")
        return job

    def list_jobs(
        self,
        *,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """List recent jobs stored in SQLite."""
        return self.jobs.list_jobs(status=status, kind=kind, limit=limit)

    async def wait_job(self, job_id: str, *, timeout_seconds: int = 180) -> Dict[str, Any]:
        """Wait until a job reaches a terminal state or ``timeout_seconds`` elapses."""
        budget = max(1, min(int(timeout_seconds or 180), 600))
        deadline = time.monotonic() + budget
        while True:
            job = self.get_job(job_id)
            if job["status"] in TERMINAL_STATUSES:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return job
            task = self._tasks.get(job_id)
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=min(2.0, remaining))
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                except Exception:
                    pass
            else:
                await asyncio.sleep(min(1.0, remaining))

    async def cancel_job(self, job_id: str) -> Dict[str, Any]:
        """Cancel a running/queued job if still active."""
        job = self.get_job(job_id)
        if job["status"] in TERMINAL_STATUSES:
            return job
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        updated = self.jobs.get_job(job_id)
        if updated and updated["status"] in TERMINAL_STATUSES:
            return updated
        return self.jobs.update_job(
            job_id,
            status="cancelled",
            progress_stage="cancelled",
            error_code="cancelled",
            error_message="Job cancelled by caller",
        ) or job

    async def download_asset(
        self,
        *,
        url: str,
        save_path: Optional[str] = None,
        filename_stem: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Download any Flow asset URL or `/tmp/...` path preserving C2PA metadata."""
        return await self.client.download_asset(
            url, default_stem=filename_stem, save_path=save_path
        )

    async def extract_qa_frames(
        self,
        *,
        video_path: str,
        timestamps: Optional[List[float]] = None,
        output_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Extract still PNG frames at QA timestamps (`[0, 2, 4, 5, 6, 8, 10]`) via ffmpeg."""
        return await extract_qa_frames(
            video_path, timestamps=timestamps, output_dir=output_dir
        )


def _json_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def create_mcp_server(
    runtime: Optional[GFlowRuntime] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> FastMCP:
    """Create and register all tools on a FastMCP server instance."""
    rt = runtime or GFlowRuntime()
    mcp = FastMCP(
        name="mcp-gflow",
        instructions=(
            "Google Flow tools backed by EasyCPA gflow plugin v0.2.0+. "
            "Use gflow_submit_video for async video generation and gflow_wait_job / "
            "gflow_job_status to monitor progress. Generated downloads preserve C2PA/SynthID metadata."
        ),
        host=host,
        port=port,
        streamable_http_path="/mcp",
    )

    @mcp.tool()
    async def gflow_status() -> str:
        """Check EasyCPA connectivity, registered models, workspace capabilities, account summary (if EASYCPA_MANAGEMENT_KEY is set), and ffmpeg availability."""
        return _json_text(await rt.status())

    @mcp.tool()
    async def gflow_accounts_list() -> str:
        """List all GFlow accounts, cached credits, paygate tiers, and health state (requires EASYCPA_MANAGEMENT_KEY)."""
        return _json_text(await rt.accounts_list())

    @mcp.tool()
    async def gflow_refresh_credits(
        token_id: Optional[int] = None,
        auto_enable: bool = False,
    ) -> str:
        """Refresh live Google Flow credits and session validity for one token_id or all accounts; set auto_enable=True to re-enable valid disabled accounts (requires EASYCPA_MANAGEMENT_KEY)."""
        return _json_text(await rt.refresh_credits(token_id=token_id, auto_enable=auto_enable))

    @mcp.tool()
    async def gflow_set_account_enabled(
        token_id: int,
        enabled: bool = True,
    ) -> str:
        """Enable or disable a GFlow account by ID (requires EASYCPA_MANAGEMENT_KEY)."""
        return _json_text(await rt.set_account_enabled(token_id=token_id, enabled=enabled))

    @mcp.tool()
    async def gflow_capabilities() -> str:
        """Return the active Google Flow model capability matrix (durations, modes, resolutions, references)."""
        return _json_text(await rt.capabilities())

    @mcp.tool()
    async def gflow_project_list() -> str:
        """List Google Flow projects bound to this workspace."""
        return _json_text(await rt.project_list())

    @mcp.tool()
    async def gflow_project_get(
        project_id: str,
        flow_project_id: Optional[str] = None,
    ) -> str:
        """Inspect a workspace-bound Google Flow project and its account tier limits."""
        return _json_text(
            await rt.project_get(project_id=project_id, flow_project_id=flow_project_id)
        )

    @mcp.tool()
    async def gflow_project_create(
        name: str,
        preferred_model: Optional[str] = None,
        project_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> str:
        """Create and pin a dedicated Google Flow project in EasyCPA."""
        return _json_text(
            await rt.project_create(
                name=name,
                preferred_model=preferred_model,
                project_id=project_id,
                operation_id=operation_id,
            )
        )

    @mcp.tool()
    async def gflow_generate_image(
        prompt: str,
        model: str = DEFAULT_IMAGE_MODEL,
        aspect_ratio: str = "9:16",
        image_size: str = "1K",
        thinking_level: Optional[str] = None,
        count: int = 1,
        reference_paths: Optional[List[str]] = None,
        reference_media_ids: Optional[List[str]] = None,
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
    ) -> str:
        """Generate or edit 1-4 image variations in a single call. Models: gflow-nano-banana-3 (14 aspects, thinking low|medium|high, native 1K/2K), gflow-nano-banana-2.1 (14 aspects, thinking minimal|low|medium|high), gflow-nano-banana-pro, gflow-nano-banana-2-lite. Aspects on 2.1/3: 1:1, 16:9, 9:16, 4:3, 3:4, 3:2, 2:3, 4:5, 5:4, 21:9, 4:1, 1:4, 8:1, 1:8."""
        return _json_text(
            await rt.generate_image(
                prompt=prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                image_size=image_size,
                thinking_level=thinking_level,
                count=count,
                reference_paths=reference_paths,
                reference_media_ids=reference_media_ids,
                save_path=save_path,
                bound_project_id=bound_project_id,
            )
        )

    @mcp.tool()
    async def gflow_submit_video(
        prompt: str,
        model: str = DEFAULT_VIDEO_MODEL,
        video_mode: str = "auto",
        duration: int = 8,
        resolution: str = "360p",
        aspect_ratio: str = "9:16",
        image_paths: Optional[List[str]] = None,
        media_ids: Optional[List[str]] = None,
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
    ) -> str:
        """Submit an async video job (Omni 1.2/1.1 Flash or Veo 3.1 Lite) and return a job_id."""
        return _json_text(
            await rt.submit_video(
                prompt=prompt,
                model=model,
                video_mode=video_mode,
                duration=duration,
                resolution=resolution,
                aspect_ratio=aspect_ratio,
                image_paths=image_paths,
                media_ids=media_ids,
                save_path=save_path,
                bound_project_id=bound_project_id,
            )
        )

    @mcp.tool()
    async def gflow_upscale_video(
        video_media_id: str,
        target: str = "720p",
        aspect_ratio: str = "9:16",
        save_path: Optional[str] = None,
        bound_project_id: Optional[str] = None,
        wait: bool = False,
        wait_timeout_seconds: int = 180,
    ) -> str:
        """Upscale a Flow video (`720p` 360p->720p, `1080p`, or `4k`). Runs async unless wait=True."""
        return _json_text(
            await rt.upscale_video(
                video_media_id=video_media_id,
                target=target,
                aspect_ratio=aspect_ratio,
                save_path=save_path,
                bound_project_id=bound_project_id,
                wait=wait,
                wait_timeout_seconds=wait_timeout_seconds,
            )
        )

    @mcp.tool()
    async def gflow_job_status(job_id: str) -> str:
        """Get current status, progress stage, media_id, and downloaded local_path for a job."""
        return _json_text(rt.get_job(job_id))

    @mcp.tool()
    async def gflow_wait_job(job_id: str, timeout_seconds: int = 180) -> str:
        """Wait up to timeout_seconds (max 600s) for a video or upscale job to complete."""
        return _json_text(await rt.wait_job(job_id, timeout_seconds=timeout_seconds))

    @mcp.tool()
    async def gflow_list_jobs(
        status: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 25,
    ) -> str:
        """List recent video, upscale, and image jobs filtered by status or kind."""
        return _json_text(rt.list_jobs(status=status, kind=kind, limit=limit))

    @mcp.tool()
    async def gflow_cancel_job(job_id: str) -> str:
        """Cancel a queued or running async job."""
        return _json_text(await rt.cancel_job(job_id))

    @mcp.tool()
    async def gflow_download_asset(
        url: str,
        save_path: Optional[str] = None,
        filename_stem: Optional[str] = None,
    ) -> str:
        """Download a Flow image/video URL to disk preserving raw bytes and C2PA metadata."""
        return _json_text(
            await rt.download_asset(
                url=url, save_path=save_path, filename_stem=filename_stem
            )
        )

    @mcp.tool()
    async def gflow_extract_qa_frames(
        video_path: str,
        timestamps: Optional[List[float]] = None,
        output_dir: Optional[str] = None,
    ) -> str:
        """Extract still PNG frames via ffmpeg (default timestamps [0,2,4,5,6,8,10] + tail) for QA."""
        return _json_text(
            await rt.extract_qa_frames(
                video_path=video_path, timestamps=timestamps, output_dir=output_dir
            )
        )

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Run mcp-gflow MCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=8765, help="HTTP bind port")
    args = parser.parse_args()

    mcp = create_mcp_server(host=args.host, port=args.port)
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
