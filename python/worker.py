# -*- coding: utf-8 -*-
"""
GFlow worker process:
Communicates with the GFlow native plugin via standard input/output (line-delimited JSON).
Executes Flow2API tasks: token management, quota inquiry, configuration, and media generation.
"""

import asyncio
import base64
import json
import os
import sys
import traceback

# 专用浏览器在后台运行，不打开空白的未登录窗口。
os.environ.setdefault("PERSONAL_BROWSER_HEADLESS", "1")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
from pathlib import Path
from typing import Any, Dict, List, Optional
from project_control import ProjectControlError

# Reconfigure standard streams to UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

# Save dedicated RPC stdout before redirecting sys.stdout to sys.stderr
_rpc_stdout = sys.stdout
sys.stdout = sys.stderr

# Ensure flow2api package is in sys.path
base_dir = Path(__file__).resolve().parent
flow_pkg = base_dir / "flow2api"
if str(flow_pkg) not in sys.path:
    sys.path.insert(0, str(flow_pkg))

# Windows event loop setup
if os.name == "nt":
    try:
        policy = getattr(asyncio, "WindowsProactorEventLoopPolicy", None)
        if policy and not isinstance(asyncio.get_event_loop_policy(), policy):
            asyncio.set_event_loop_policy(policy())
    except Exception:
        pass


def get_gflow_model_catalog() -> List[Dict[str, Any]]:
    """返回供 EasyCPA 与客户端模型选择器展示的核心模型列表（7 个活跃模型）。

    包括 4 个图片模型与 3 个视频模型（Omni 1.2 Flash、Omni 1.1 Flash 与 Veo 3.1 Lite）。
    upscale 与历史别名保留在后端路由中，不在选择器暴露。
    """
    base_models = [
        ("gflow-nano-banana-pro", "nano-banana-pro", "image", "Nano Banana Pro", "Google Flow core image model - supports 1:1, 16:9, 9:16, 4:3, 3:4 with 1K/2K/4K and batch count 1-4"),
        ("gflow-nano-banana-2-lite", "nano-banana-2-lite", "image", "Nano Banana 2 Lite", "Google Flow core image model - supports 1:1, 16:9, 9:16, 4:3, 3:4 with 1K/2K/4K and batch count 1-4"),
        ("gflow-nano-banana-2.1", "nano-banana-2.1", "image", "Nano Banana 2.1", "Google Flow image model - supports 14 aspect ratios, thinking_level (minimal/low/medium/high), 1K/2K/4K and batch count 1-4"),
        ("gflow-nano-banana-3", "nano-banana-3", "image", "Nano Banana 3", "Google Flow latest image model (Paper Volcano) - supports 14 aspect ratios, thinking_level (low/medium/high), native 1K/2K (4K upscaled) and batch count 1-4"),
        ("gflow-omni-1.2-flash", "omni-1.2-flash", "video", "Omni 1.2 Flash", "Google Flow video model - supports 3s-15s durations, 360p/720p, frames (start/end) and up to 10 reference elements"),
        ("gflow-omni-1.1-flash", "omni-1.1-flash", "video", "Omni 1.1 Flash", "Google Flow legacy video model (until Dec 5) - supports 4s/6s/8s/10s durations with automatic landscape/portrait mapping"),
        ("gflow-veo-3.1-lite", "veo-3.1-lite", "video", "Veo 3.1 - Lite", "Google Flow video model - supports 4s/6s/8s durations with frames and elements routing"),
    ]
    models = []
    for mid, orig_id, mtype, dname, desc in base_models:
        models.append({
            "id": mid,
            "original_id": orig_id,
            "type": mtype,
            "display_name": dname,
            "description": desc,
        })
    return models


class GFlowService:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = self.data_dir / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = str(self.data_dir / "flow.db")

        self.db = None
        self.proxy_manager = None
        self.flow_client = None
        self.token_manager = None
        self.concurrency_manager = None
        self.load_balancer = None
        self.generation_handler = None
        self.project_control = None
        self.initialized = False
        self.initialization_lock = asyncio.Lock()
        self.account_validation_failures = {}
        self._tier_reconcile_task = None

    async def initialize(self):
        async with self.initialization_lock:
            await self._initialize()

    async def _initialize(self):
        if self.initialized:
            return

        from src.core.config import config
        from src.core.database import Database
        from src.services.proxy_manager import ProxyManager
        from src.services.flow_client import FlowClient
        from src.services.token_manager import TokenManager
        from src.services.concurrency_manager import ConcurrencyManager
        from src.services.load_balancer import LoadBalancer
        from src.services.generation_handler import GenerationHandler
        from generation_progress import GenerationProgressMixin
        from src.api import routes

        self.db = Database(self.db_path)
        is_first = not self.db.db_exists()
        await self.db.init_db()

        raw_cfg = config.get_raw_config()
        if is_first:
            await self.db.init_config_from_toml(raw_cfg, is_first_startup=True)
        else:
            await self.db.check_and_migrate_db(raw_cfg)

        # Replace shared/empty secrets with random ones before anything reads
        # the admin config. The plaintext values are written once to
        # admin-credentials.txt next to flow.db.
        await self.db.ensure_bootstrap_credentials()

        await self.db.reload_config_to_memory()
        # 一次用户生成只尝试一次；防止失败重启浏览器并重复提交。
        config.set_flow_max_retries(1)

        self.proxy_manager = ProxyManager(self.db)
        from browser_diagnostics import BrowserDiagnosticFlowMixin
        from flow_adapter_2026 import Flow2026ClientMixin, Flow2026HandlerMixin, register_modern_models
        register_modern_models(GenerationHandler_module := __import__("src.services.generation_handler", fromlist=["MODEL_CONFIG"]).MODEL_CONFIG)
        class PluginFlowClient(Flow2026ClientMixin, BrowserDiagnosticFlowMixin, FlowClient):
            pass
        self.flow_client = PluginFlowClient(self.proxy_manager, self.db)
        # 保留 flow2api 自身的分步骤超时；整项任务由 GenerationManager 截止和取消。
        from project_control import ProjectControl, PoolDatabase, BoundTokenManager, BoundLoadBalancer
        self.project_control = ProjectControl(self)
        await self.project_control.initialize()
        self.token_manager = TokenManager(PoolDatabase(self.db), self.flow_client)
        self.concurrency_manager = ConcurrencyManager()
        self.load_balancer = LoadBalancer(self.token_manager, self.concurrency_manager)
        class PluginGenerationHandler(Flow2026HandlerMixin, GenerationProgressMixin, GenerationHandler):
            pass

        self.generation_handler = PluginGenerationHandler(
            self.flow_client,
            BoundTokenManager(self.token_manager),
            BoundLoadBalancer(self.load_balancer, self.token_manager),
            self.db,
            self.concurrency_manager,
            self.proxy_manager,
        )

        # Set cache dir to our local tmp_dir
        self.generation_handler.file_cache.cache_dir = self.tmp_dir
        self.generation_handler.file_cache.default_timeout = config.cache_timeout

        tokens = await self.token_manager.get_all_tokens()
        await self.concurrency_manager.initialize(tokens)

        # Register handler into routes module so normalization works
        routes.set_generation_handler(self.generation_handler)
        self.token_manager.start_protocol_refresher()
        self._tier_reconcile_task = asyncio.create_task(
            self._reconcile_account_tiers_on_startup()
        )

        self.initialized = True
        sys.stderr.write(f"[GFlowService] Initialized. DB={self.db_path}, Accounts={len(tokens)}\n")
        sys.stderr.flush()

    async def _reconcile_account_tiers_on_startup(self):
        """Re-read active accounts' real Flow paygate tiers without delaying startup."""
        try:
            tokens = await self.token_manager.get_all_tokens()
            for token in tokens:
                if not getattr(token, "is_active", False):
                    continue
                if not str(getattr(token, "google_cookies", "") or "").strip():
                    continue
                try:
                    info = await self.flow_client.get_credits(
                        getattr(token, "at", ""),
                        google_cookies=token.google_cookies,
                        token_id=token.id,
                    )
                    tier = info.get("userPaygateTier")
                    credits = info.get("credits")
                    updates = {}
                    if tier and tier != getattr(token, "user_paygate_tier", None):
                        updates["user_paygate_tier"] = tier
                    if isinstance(credits, int) and credits != getattr(token, "credits", None):
                        updates["credits"] = credits
                    if updates:
                        await self.db.update_token(token.id, **updates)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def shutdown(self):
        task = self._tier_reconcile_task
        self._tier_reconcile_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.token_manager is not None:
            await self.token_manager.stop_protocol_refresher()

    def send_line(self, data: Dict[str, Any]):
        out = json.dumps(data, ensure_ascii=False)
        _rpc_stdout.write(out + "\n")
        _rpc_stdout.flush()

    async def handle_ping(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        return {"pong": True}

    def _account_health(self, token):
        from account_health import account_health
        cache = getattr(self.token_manager, "_at_validation_cache", {})
        failures = getattr(self, "account_validation_failures", {})
        return account_health(
            token, recent_validation_expires=cache.get(token.id, 0),
            validation_failure=failures.get(token.id),
        )

    async def handle_status(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        tokens = await self.token_manager.get_all_tokens()
        from account_health import summarize_account_health
        health = {t.id: self._account_health(t) for t in tokens}
        summary = summarize_account_health(tokens, health)
        return {
            "initialized": self.initialized,
            "python": sys.executable,
            "version": sys.version.split()[0],
            "database_path": self.db_path,
            "cache_dir": str(self.tmp_dir),
            **summary,
            "extension_sync": getattr(self, "last_extension_sync", None),
            "sync_revision": "20261017.3",
        }

    async def handle_list_tokens(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        tokens = await self.token_manager.get_all_tokens()
        from account_health import mask_email
        items = []
        for t in tokens:
            items.append({
                "id": t.id,
                "email": mask_email(t.email),
                "name": t.name or "",
                "remark": t.remark or "",
                "is_active": t.is_active,
                "health": self._account_health(t),
                "credits": t.credits,
                "user_paygate_tier": t.user_paygate_tier or "FREE",
                "current_project_id": t.current_project_id or "",
                "current_project_name": t.current_project_name or "",
                "image_enabled": t.image_enabled,
                "video_enabled": t.video_enabled,
                "ban_reason": t.ban_reason,
                "banned_at": t.banned_at.isoformat() if t.banned_at else None,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
                "use_count": t.use_count,
            })
        return {"tokens": items, "total": len(items)}

    async def handle_add_token(self, params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        from credentials import normalize_account_input
        st, google_cookies = normalize_account_input(params.get("st"), params.get("google_cookies"))
        project_id = params.get("project_id", "").strip() or None
        project_name = params.get("project_name", "").strip() or None
        remark = params.get("remark", "").strip() or None
        captcha_proxy = params.get("captcha_proxy_url", "").strip() or None

        token_st = st
        if not token_st and not google_cookies:
            raise ValueError("Cookie or st must not be empty")

        new_token = await self.token_manager.add_token(
            st=token_st,
            project_id=project_id,
            project_name=project_name,
            remark=remark,
            captcha_proxy_url=captcha_proxy,
            google_cookies=google_cookies or None,
        )
        if google_cookies:
            await self.token_manager.update_token(
                new_token.id,
                google_cookies=google_cookies,
            )

        try:
            await self.token_manager.refresh_credits(new_token.id)
        except Exception as e:
            sys.stderr.write(f"[GFlowService] Warning: credit refresh failed on add: {e}\n")

        return {"success": True, "token_id": new_token.id}

    async def refresh_extension_login(self, cookies, email):
        from src.services.protocol_login import protocol_loginer
        proxy = await self.proxy_manager.get_request_proxy_url()
        return await protocol_loginer.login(
            cookies, proxy=proxy, email=email,
        )

    async def handle_extension_sync(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from extension_sync import ExtensionSyncError, sync_extension_account
        try:
            result = await sync_extension_account(self, params)
        except ExtensionSyncError as error:
            result = error.result()
        # 留下可公开的最近诊断，便于定位用户重试；不保留请求或 Cookie。
        self.last_extension_sync = {
            "success": result.get("success", False),
            "error": result.get("error"),
        }
        return result

    async def handle_delete_token(self, params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        tid = params.get("token_id")
        if not tid:
            raise ValueError("token_id is required")
        await self.token_manager.delete_token(int(tid))
        return {"success": True}

    async def handle_toggle_token(self, params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        tid = int(params.get("token_id", 0))
        enabled = bool(params.get("enabled", True))
        if enabled:
            await self.token_manager.enable_token(tid)
        else:
            await self.token_manager.disable_token(tid)
        return {"success": True, "token_id": tid, "is_active": enabled}

    async def handle_refresh_credits(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """手动查额仅调用原版额度接口；失败不伪装成零余额，也不启动登录浏览器。"""
        await self.initialize()
        tid = int(params.get("token_id", 0))
        token = await self.db.get_token(tid)
        if token is None:
            return {"success": False, "status_code": 404,
                    "error": {"code": "gflow_account_not_found", "message": "GFlow account not found"}}
        try:
            result = await self.flow_client.get_credits(
                token.at, google_cookies=token.google_cookies, token_id=tid,
            )
        except Exception as error:
            from extension_sync import classify_sync_failure
            failure = classify_sync_failure(error)
            self.account_validation_failures[tid] = failure.code
            self.token_manager._clear_at_validation_cache(tid)
            if failure.code == "gflow_google_auth_rejected":
                return {"success": False, "status_code": 401,
                        "error": {"code": "gflow_session_expired",
                                  "message": "Google did not accept the stored GFlow session; refresh it with the login assistant from a signed-in Flow page. The previous balance is preserved."}}
            return failure.result()
        credits = int(result.get("credits", 0))
        await self.db.update_token(
            tid, credits=credits, user_paygate_tier=result.get("userPaygateTier"),
        )
        self.token_manager._mark_at_valid(tid)
        self.account_validation_failures.pop(tid, None)
        return {"success": True, "credits": credits}

    async def handle_get_config(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        from src.core.config import config as _cfg

        await self.initialize()
        cap_cfg = await self.db.get_captcha_config()
        proxy_cfg = await self.db.get_proxy_config()
        call_cfg = await self.db.get_call_logic_config()
        cache_cfg = await self.db.get_cache_config()

        return {
            "captcha": {
                "method": cap_cfg.captcha_method,
                "yescaptcha_api_key": cap_cfg.yescaptcha_api_key or "",
                "yescaptcha_base_url": cap_cfg.yescaptcha_base_url or "",
                "twocaptcha_api_key": cap_cfg.twocaptcha_api_key or "",
                "capsolver_api_key": cap_cfg.capsolver_api_key or "",
            },
            "proxy": {
                "enabled": proxy_cfg.enabled if proxy_cfg else False,
                "url": getattr(proxy_cfg, "proxy_url", "") if proxy_cfg else "",
            },
            "call_logic": {
                "mode": getattr(call_cfg, "call_mode", "polling") if call_cfg else "polling",
            },
            "cache": {
                "timeout": cache_cfg.cache_timeout if cache_cfg else 7200,
            },
            "generation": {
                "unsafe_retries": _cfg.unsafe_generation_retries,
            }
        }

    async def handle_update_config(self, params: Dict[str, Any]) -> Dict[str, Any]:
        await self.initialize()
        if "captcha" in params:
            c = params["captcha"]
            await self.db.update_captcha_config(
                captcha_method=c.get("method"),
                yescaptcha_api_key=c.get("yescaptcha_api_key"),
                yescaptcha_base_url=c.get("yescaptcha_base_url"),
                twocaptcha_api_key=c.get("twocaptcha_api_key"),
                capsolver_api_key=c.get("capsolver_api_key"),
            )
            await self.db.reload_config_to_memory()
        if "proxy" in params:
            p = params["proxy"]
            await self.proxy_manager.update_proxy_config(
                enabled=bool(p.get("enabled")),
                proxy_url=p.get("url"),
            )
        if "generation" in params:
            from src.core.config import config as _cfg
            g = params["generation"] or {}
            unsafe_retries = g.get("unsafe_retries")
            if unsafe_retries is not None:
                await self.db.update_generation_config(unsafe_retries=unsafe_retries)
                _cfg.set_unsafe_generation_retries(unsafe_retries)
        if "call_logic" in params:
            from src.core.config import config as _cfg
            c = params["call_logic"] or {}
            mode = c.get("mode")
            if mode is not None:
                await self.db.update_call_logic_config(mode)
                _cfg.set_call_logic_mode(mode)
        if "cache" in params:
            from src.core.config import config as _cfg
            ca = params["cache"] or {}
            timeout = ca.get("timeout")
            if timeout is not None:
                await self.db.update_cache_config(timeout=timeout)
                _cfg.set_cache_timeout(timeout)
        return {"success": True}

    async def handle_list_models(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        return {"models": get_gflow_model_catalog()}

    async def handle_project_control(self, params: Dict[str, Any]):
        from project_control import parse_control_request, completion, error_completion
        request = None
        try:
            request = parse_control_request(params)
            await self.initialize()
            return completion(await self.project_control.handle(request))
        except ProjectControlError as error:
            return error_completion(error, instance_id=getattr(getattr(self, "project_control", None), "instance_id", ""),
                                    workspace_id=request.get("workspaceId") if request else None)
        except Exception:
            # 不把凭据、数据库路径或上游原始异常带入公开控制响应。
            return error_completion(ProjectControlError("project_control_unavailable", "Project service is temporarily unavailable; check the plugin log", 503),
                                    instance_id=getattr(getattr(self, "project_control", None), "instance_id", ""),
                                    workspace_id=request.get("workspaceId") if request else None)

    async def handle_chat_completion(self, req_id: str, params: Dict[str, Any]):
        from project_control import CONTROL_MODEL, CURRENT_BINDING, ProjectControlError
        context = None
        try:
            if params.get("model") == CONTROL_MODEL:
                # The versioned control protocol is a nonstream operation;
                # SSE is only its transport wrapper at the host boundary.
                control_params = dict(params)
                control_params["stream"] = False
                result = await self.handle_project_control(control_params)
                if params.get("stream"):
                    # Control probes use the same native stream boundary without
                    # starting a Google media request.
                    streamed = dict(result)
                    streamed["object"] = "chat.completion.chunk"
                    streamed["choices"] = [{"index": choice.get("index", 0),
                        "delta": choice.get("message", {}),
                        "finish_reason": choice.get("finish_reason", "stop")}
                        for choice in result.get("choices", [])]
                    self.send_line({"id": req_id, "stream": True,
                        "chunk": "data: " + json.dumps(streamed, ensure_ascii=False) + "\n\n"})
                    self.send_line({"id": req_id, "stream": True, "chunk": "data: [DONE]\n\n"})
                self.send_line({"id": req_id, "done": True, "result": result})
                return
            await self.initialize()
            binding = None
            if any(field in params for field in ("gflow_workspace_id", "gflow_project_id", "gflow_instance_id")):
                binding = await self.project_control.binding_from_request(params)
            context = CURRENT_BINDING.set(binding)
            from generation_progress import progress_scope
            emit = (lambda chunk: self.send_line({"id": req_id, "stream": True, "chunk": chunk})) if params.get("stream") else None
            from browser_diagnostics import browser_diagnostic_scope
            with progress_scope(emit), browser_diagnostic_scope():
                await self._handle_chat_completion(req_id, params)
        except ProjectControlError as error:
            self.send_line({"id": req_id, "done": True, "error": error.payload()})
        finally:
            if context is not None:
                CURRENT_BINDING.reset(context)

    async def _handle_upscale_completion(self, req_id: str, params: Dict[str, Any], spec) -> None:
        """Upscale an existing Flow video (1080p/4K) and return its media URL.

        Exposed as the pseudo-models ``gflow-upscale-1080p`` / ``gflow-upscale-4k``
        so the operation is reachable through the normal chat-completions route.
        """
        import asyncio as _asyncio
        import base64 as _base64
        import time as _time

        from src.core.logger import debug_logger

        resolution, model_key = spec

        def fail(code: str, message: str) -> None:
            self.send_line({
                "id": req_id,
                "done": True,
                "error": {"type": code, "message": message},
            })

        media_id = str(params.get("video_media_id") or "").strip()
        if not media_id:
            fail("invalid_request", "video_media_id is required for an upscale request")
            return

        await self.initialize()

        from project_control import BoundLoadBalancer, CURRENT_BINDING

        tier_model = model_key or (
            "veo_3_1_upsampler_4k"
            if "4K" in str(resolution or "").upper()
            else "veo_3_1_upsampler_1080p"
            if "1080P" in str(resolution or "").upper()
            else None
        )
        binding = CURRENT_BINDING.get()
        token = None
        project_id = str(params.get("project_id") or "").strip()

        if binding is not None:
            bound_project = str(binding.get("flow_project_id") or "").strip()
            if project_id and bound_project and project_id != bound_project:
                fail("project_binding_conflict", "The project's Google Flow id does not match the stored binding")
                return
            wanted_token = params.get("token_id")
            if wanted_token is not None and int(wanted_token) != int(binding["token_id"]):
                fail("project_account_conflict", "The upscale account does not match the project owner")
                return
            bound_balancer = (
                self.load_balancer
                if isinstance(self.load_balancer, BoundLoadBalancer)
                else BoundLoadBalancer(self.load_balancer, self.token_manager)
            )
            token = await bound_balancer.select_token(
                for_video_generation=True,
                model=tier_model,
                reserve=False,
                track_pending=False,
            )
            if not token:
                fail("no_account", "no active account available for upscale")
                return
            project_id = project_id or bound_project
        else:
            active_tokens = await self.token_manager.get_active_tokens()
            if not active_tokens:
                fail("no_account", "no active account available for upscale")
                return

            wanted_token = params.get("token_id")
            if wanted_token is None and getattr(self, "db", None) is not None and hasattr(self.db, "get_task"):
                try:
                    task = await self.db.get_task(media_id)
                except Exception:
                    task = None
                if task is not None and getattr(task, "token_id", None) is not None:
                    wanted_token = task.token_id

            if wanted_token is not None:
                candidate = next(
                    (
                        item
                        for item in active_tokens
                        if int(getattr(item, "id", 0) or 0) == int(wanted_token)
                    ),
                    None,
                )
                if candidate is None:
                    fail("no_account", f"owning account token={wanted_token} is not active for upscale")
                    return
                if tier_model:
                    from src.core.account_tiers import supports_model_for_tier, get_paygate_tier_label, get_required_paygate_tier_for_model

                    if not supports_model_for_tier(tier_model, getattr(candidate, "user_paygate_tier", None)):
                        req_tier = get_required_paygate_tier_for_model(tier_model)
                        fail(
                            "account_tier_too_low",
                            f"Upscale requires a {get_paygate_tier_label(req_tier)} account",
                        )
                        return
                ensure_valid = getattr(self.token_manager, "ensure_valid_token", None)
                token = await ensure_valid(candidate) if callable(ensure_valid) else candidate
            else:
                token = await self.load_balancer.select_token(
                    for_video_generation=True,
                    model=tier_model,
                    reserve=False,
                    track_pending=False,
                )

            if not token:
                fail("no_account", "no usable account available for upscale")
                return

            if not project_id and getattr(self, "flow_client", None) is not None and hasattr(self.flow_client, "get_media"):
                try:
                    media_info = await self.flow_client.get_media(
                        at=token.at,
                        media_name=media_id,
                        google_cookies=getattr(token, "google_cookies", None),
                        token_id=token.id,
                    )
                    if isinstance(media_info, dict):
                        project_id = str(media_info.get("projectId") or "").strip()
                except Exception:
                    project_id = ""

        project_id = project_id or str(getattr(token, "current_project_id", "") or "").strip()
        if not project_id:
            fail("invalid_request", "project_id is required (token has no bound project)")
            return

        aspect_raw = str(params.get("aspect_ratio") or "portrait").strip().lower()
        if aspect_raw in {"auto", "none", "source"}:
            aspect_ratio = None
        elif aspect_raw in {"landscape", "16:9", "horizontal"}:
            aspect_ratio = "VIDEO_ASPECT_RATIO_LANDSCAPE"
        else:
            aspect_ratio = "VIDEO_ASPECT_RATIO_PORTRAIT"

        is_stream = bool(params.get("stream", False))
        emit = (
            lambda text: self.send_line({"id": req_id, "stream": True, "chunk": text})
        ) if is_stream else None

        debug_logger.log_info(
            f"[VIDEO UPSAMPLE] submit media={media_id} project={project_id} "
            f"resolution={resolution} model={model_key} token={token.id}"
        )

        try:
            result = await self.flow_client.upsample_video(
                at=token.at,
                project_id=project_id,
                video_media_id=media_id,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                model_key=model_key,
                user_paygate_tier=str(
                    getattr(token, "user_paygate_tier", "PAYGATE_TIER_NOT_PAID")
                    or "PAYGATE_TIER_NOT_PAID"
                ),
                token_id=token.id,
                token_video_concurrency=getattr(token, "video_concurrency", None),
                google_cookies=getattr(token, "google_cookies", None),
            )
        except Exception as error:
            fail("upscale_submit_failed", f"{type(error).__name__}: {error}")
            return

        operations = result.get("operations") or []
        if not operations:
            fail("upscale_submit_failed", "upsample request returned no operations")
            return

        try:
            from src.core.config import config as _flow_config

            timeout_seconds = int(getattr(_flow_config, "upsample_timeout", 300) or 300)
        except Exception:
            timeout_seconds = 300

        operation_id = str(
            (operations[0] or {}).get("name")
            or ((operations[0] or {}).get("operation") or {}).get("name")
            or ""
        ).strip()
        if not operation_id:
            fail("upscale_submit_failed", "upsample request returned no media id")
            return

        deadline = _time.monotonic() + timeout_seconds
        last_status = ""
        video_url = ""
        media_name = operation_id

        # Flow publishes the upscaled video as "<media id>_upsampled" and the
        # as29s media lookup (get_media) is what the web UI itself calls once
        # the render finishes. Polling that is more reliable than the status
        # enums, which carry no URL for upscale operations.
        while _time.monotonic() < deadline:
            media_result = None
            try:
                media_result = await self.flow_client.get_media(
                    at=token.at,
                    media_name=operation_id,
                    google_cookies=getattr(token, "google_cookies", None),
                    token_id=token.id,
                    project_id=project_id,
                    operation_id=operation_id,
                )
            except Exception as error:
                last_status = f"{type(error).__name__}: {error}"[:200]
            if media_result:
                found_url = str(
                    (media_result.get("video") or {}).get("fifeUrl") or ""
                ).strip()
                if found_url:
                    video_url = found_url
                    last_status = "MEDIA_GENERATION_STATUS_SUCCESSFUL"
                    break
                last_status = "media not ready"
            if emit:
                emit(
                    "data: "
                    + json.dumps(
                        {"gflow_progress": {"stage": "upscale_polling", "status": last_status}},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
            await _asyncio.sleep(5)

        if not video_url:
            fail(
                "upscale_timeout",
                f"upsample did not expose a media URL within {timeout_seconds}s "
                f"(media={operation_id}, last: {last_status or 'unknown'})",
            )
            return

        if not video_url and media_name:
            try:
                media_result = await self.flow_client.get_media(
                    token.at,
                    media_name,
                    token_id=token.id,
                    google_cookies=getattr(token, "google_cookies", None),
                    project_id=project_id,
                )
                encoded = (media_result.get("video") or {}).get("encodedVideo") or ""
                if encoded:
                    target = os.path.join(self.tmp_dir, f"upscale-{media_id}.mp4")
                    with open(target, "wb") as handle:
                        handle.write(_base64.b64decode(encoded))
                    video_url = f"/tmp/{os.path.basename(target)}"
            except Exception as error:
                debug_logger.log_error(f"[VIDEO UPSAMPLE] get_media failed: {error}")

        if not video_url:
            fail(
                "upscale_no_media",
                "upsample finished but no media URL was returned: "
                + json.dumps(completed_operation, ensure_ascii=False)[:600],
            )
            return

        content = (
            f"<video src='{video_url}' data-media-id='{media_name}' data-source-media-id='{media_id}' controls "
            f"style='max-width:100%'></video>\n"
            f"upscaled: {resolution} | model: {model_key} | media: {media_name} | source: {media_id}"
        )
        response = {
            "id": f"chatcmpl-upscale-{int(_time.time())}",
            "object": "chat.completion",
            "created": int(_time.time()),
            "model": "flow2api",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "gflow_upscale": {
                "object": "video.upscale",
                "video_media_id": media_id,
                "resolution": resolution,
                "model_key": model_key,
                "url": video_url,
                "media_name": media_name,
                "raw_status": last_status,
            },
        }
        debug_logger.log_info(f"[VIDEO UPSAMPLE] completed url={video_url}")

        if is_stream:
            chunk = dict(response)
            chunk["object"] = "chat.completion.chunk"
            chunk["choices"] = [
                {
                    "index": 0,
                    "delta": response["choices"][0]["message"],
                    "finish_reason": "stop",
                }
            ]
            self.send_line(
                {
                    "id": req_id,
                    "stream": True,
                    "chunk": "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n",
                }
            )
            self.send_line({"id": req_id, "stream": True, "chunk": "data: [DONE]\n\n"})
        self.send_line({"id": req_id, "done": True, "result": response})

    @staticmethod
    def _build_gflow_media_envelope(req_opts: Dict[str, Any]) -> Dict[str, Any]:
        info = dict(req_opts.get("last_media") or {})
        if req_opts.get("effective_video_mode"):
            info["video_mode"] = req_opts["effective_video_mode"]
        if req_opts.get("active_resolution"):
            info["resolution"] = req_opts["active_resolution"]
        if req_opts.get("uploaded_media"):
            info["uploaded_media"] = list(req_opts["uploaded_media"])
        if req_opts.get("generated_images"):
            info["images"] = list(req_opts["generated_images"])
        return info

    @classmethod
    def _attach_gflow_media_to_sse(cls, chunk: str, req_opts: Dict[str, Any]) -> str:
        has_meta = bool(req_opts.get("last_media") or req_opts.get("uploaded_media") or req_opts.get("generated_images"))
        if not has_meta or not isinstance(chunk, str) or not chunk.startswith("data: "):
            return chunk
        body = chunk[6:].strip()
        if not body or body == "[DONE]":
            return chunk
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return chunk
        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        if not isinstance(choices, list) or not choices:
            return chunk
        if choices[0].get("finish_reason") != "stop":
            return chunk
        envelope = cls._build_gflow_media_envelope(req_opts)
        parsed["gflow_media"] = envelope
        if envelope.get("uploaded_media") and isinstance(choices[0].get("delta"), dict):
            delta = choices[0]["delta"]
            existing_content = str(delta.get("content") or "")
            marker = json.dumps(envelope["uploaded_media"], ensure_ascii=False)
            delta["content"] = f"{existing_content}\n<!-- gflow_uploaded_media:{marker} -->"
        return "data: " + json.dumps(parsed, ensure_ascii=False) + "\n\n"

    async def _handle_chat_completion(self, req_id: str, params: Dict[str, Any]):
        await self.initialize()
        from model_adapter import normalize_model_alias, resolve_model_name
        from src.services.generation_handler import MODEL_CONFIG
        from src.api.routes import (
            ChatCompletionRequest,
            _normalize_openai_request,
            _collect_non_stream_result,
            _parse_handler_result,
            _iterate_openai_stream,
        )

        model_raw = params.get("model", "")
        if model_raw.startswith("gflow-"):
            actual_model = model_raw[len("gflow-"):]
        else:
            actual_model = model_raw

        upscale_spec = {
            "upscale-360p-to-720p": ("VIDEO_RESOLUTION_720P", "omni_upsampler_360p"),
            "upscale-1080p": ("VIDEO_RESOLUTION_1080P", "veo_3_1_upsampler_1080p"),
            "upscale-4k": ("VIDEO_RESOLUTION_4K", "veo_3_1_upsampler_4k"),
            "upscale-1080p-nokey": ("VIDEO_RESOLUTION_1080P", ""),
            "upscale-4k-nokey": ("VIDEO_RESOLUTION_4K", ""),
            "upscale-720p": ("VIDEO_RESOLUTION_720P", ""),
        }.get(actual_model)
        if upscale_spec:
            await self._handle_upscale_completion(req_id, params, upscale_spec)
            return

        params_clean = dict(params)
        params_clean["model"] = normalize_model_alias(actual_model)

        active_tokens = await self.token_manager.get_active_tokens()
        if not active_tokens:
            from generation_errors import account_pool_error
            self.send_line({
                "id": req_id, "done": True,
                "error": account_pool_error(await self.token_manager.get_all_tokens()),
            })
            return

        is_stream = bool(params.get("stream", False))
        base_url_override = "/v0/management/plugins/gflow/api"

        try:
            from flow_adapter_2026 import request_options_scope
            with request_options_scope(params) as req_opts:
                req_obj = ChatCompletionRequest(**params_clean)
                normalized = await _normalize_openai_request(req_obj)
                normalized.model = resolve_model_name(
                    actual_model, request=req_obj, model_config=MODEL_CONFIG,
                    images=normalized.images,
                )

                if is_stream:
                    async for chunk in _iterate_openai_stream(normalized, base_url_override):
                        from generation_errors import generation_error
                        error = generation_error(chunk)
                        if error:
                            from browser_diagnostics import diagnose_browser_error
                            error = diagnose_browser_error(error)
                            # Send failure through the native executor error channel.
                            # An error inside a normal SSE chunk is counted as success by the host.
                            self.send_line({"id": req_id, "done": True, "error": error})
                            return
                        from media_response import inline_cached_images
                        chunk = inline_cached_images(chunk, self.tmp_dir)
                        chunk = self._attach_gflow_media_to_sse(chunk, req_opts)
                        self.send_line({
                            "id": req_id,
                            "stream": True,
                            "chunk": chunk,
                        })
                    self.send_line({
                        "id": req_id,
                        "stream": True,
                        "done": True,
                    })
                else:
                    raw_chunk = await _collect_non_stream_result(
                        normalized.model,
                        normalized.prompt,
                        normalized.images,
                        base_url_override=base_url_override,
                        video_media_id=normalized.video_media_id,
                    )
                    payload = _parse_handler_result(raw_chunk)
                    from generation_errors import generation_error
                    error = generation_error(payload)
                    if error:
                        from browser_diagnostics import diagnose_browser_error
                        error = diagnose_browser_error(error)
                        self.send_line({"id": req_id, "done": True, "error": error})
                        return
                    from media_response import inline_cached_images
                    payload = inline_cached_images(payload, self.tmp_dir)
                    if isinstance(payload, dict) and (req_opts.get("last_media") or req_opts.get("uploaded_media") or req_opts.get("generated_images")):
                        payload["gflow_media"] = self._build_gflow_media_envelope(req_opts)
                    self.send_line({
                        "id": req_id,
                        "done": True,
                        "result": payload,
                    })
        except ProjectControlError:
            raise
        except ValueError as e:
            self.send_line({
                "id": req_id,
                "done": True,
                "error": {
                    "message": str(e),
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                    "status_code": 400,
                }
            })
        except Exception as e:
            tb = traceback.format_exc()
            sys.stderr.write(f"[GFlowService] Generation error: {tb}\n")
            self.send_line({
                "id": req_id,
                "done": True,
                "error": {
                    "message": str(e),
                    "type": "generation_error",
                    "traceback": tb,
                    "status_code": 500,
                }
            })


async def main():
    if len(sys.argv) > 1:
        data_dir = Path(sys.argv[1])
    else:
        data_dir = Path(__file__).resolve().parent.parent / "data"

    from generation_lifecycle import GenerationLifecycle
    from worker_dispatch import ManagementDispatcher
    service = GFlowService(data_dir)
    lifecycle = GenerationLifecycle(service)
    dispatcher = ManagementDispatcher(service)
    await lifecycle.start()
    service.send_line({"ready": True, "pid": os.getpid(), "data_dir": str(data_dir)})

    loop = asyncio.get_running_loop()

    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        line = line.strip()
        if not line:
            continue

        try:
            msg = json.loads(line)
        except Exception as e:
            sys.stderr.write(f"[GFlowService] Invalid JSON: {e}\n")
            continue

        req_id = msg.get("id", "")
        cmd = msg.get("cmd", "")
        params = msg.get("params", {})

        if cmd == "shutdown":
            service.send_line({"id": req_id, "done": True, "result": {"shutdown": True}})
            break

        if cmd == "chat_completion":
            from project_control import CONTROL_MODEL
            if params.get("model") == CONTROL_MODEL:
                dispatcher.submit(req_id, "project_control", params)
            else:
                lifecycle.submit(req_id, params)
            continue

        dispatcher.submit(req_id, cmd, params)

    await dispatcher.shutdown()
    await lifecycle.shutdown()
    await service.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
