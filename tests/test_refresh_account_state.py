"""Refresh failure must not silently disable a healthy account."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/flow2api"))
from src.services.token_manager import TokenManager


class RefreshStateTests(unittest.IsolatedAsyncioTestCase):
    async def run_failure(self, reason):
        token = SimpleNamespace(id=1, st="fake", google_cookies="fake",
                                last_st_refresh_result="RuntimeError: account browser tab unavailable")
        manager = TokenManager.__new__(TokenManager)
        manager._refresh_locks = {}
        manager._refresh_lock_guard = asyncio.Lock()
        manager._get_token_lock = AsyncMock(return_value=asyncio.Lock())
        manager.db = SimpleNamespace(get_token=AsyncMock(return_value=token),
                                     update_token=AsyncMock())
        manager._do_refresh_at = AsyncMock(return_value=False)
        manager._try_refresh_st = AsyncMock(return_value=None)
        manager._last_at_refresh_error = {1: reason}
        manager._clear_at_validation_cache = Mock()
        manager.flow_client = SimpleNamespace()
        self.assertFalse(await manager._refresh_at_inner(1))
        return manager

    async def test_browser_failure_keeps_account_enabled(self):
        manager = await self.run_failure("Flow frontend RPC rejected: PUBLIC_ERROR_UNUSUAL_ACTIVITY")
        manager.db.update_token.assert_not_awaited()

    async def test_expired_session_records_precise_reason(self):
        manager = await self.run_failure("FlowBootstrapError: Flow login authentication failed: Google Cookie expired")
        change = manager.db.update_token.await_args.kwargs
        self.assertFalse(change["is_active"])
        self.assertEqual(change["ban_reason"], "session_expired")

    async def test_enable_token_clears_stale_refresh_error(self):
        manager = TokenManager.__new__(TokenManager)
        manager.db = SimpleNamespace(update_token=AsyncMock(), reset_error_count=AsyncMock())
        await manager.enable_token(1)
        kwargs = manager.db.update_token.await_args.kwargs
        self.assertTrue(kwargs["is_active"])
        self.assertIsNone(kwargs["ban_reason"])
        self.assertEqual(kwargs["last_st_refresh_result"], "")

    async def test_protocol_refresh_runs_within_45_min_cap_or_near_expiry(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        due_token = SimpleNamespace(
            id=1, is_active=True, auto_refresh_enabled=True, google_cookies="SID=1",
            refresh_interval_minutes=120,
            last_st_refresh_at=now - timedelta(minutes=50),
            at_expires=now + timedelta(hours=3),
        )
        near_expiry_token = SimpleNamespace(
            id=2, is_active=True, auto_refresh_enabled=True, google_cookies="SID=2",
            refresh_interval_minutes=120,
            last_st_refresh_at=now - timedelta(minutes=10),
            at_expires=now + timedelta(minutes=15),
        )
        fresh_token = SimpleNamespace(
            id=3, is_active=True, auto_refresh_enabled=True, google_cookies="SID=3",
            refresh_interval_minutes=120,
            last_st_refresh_at=now - timedelta(minutes=10),
            at_expires=now + timedelta(hours=3),
        )
        manager = TokenManager.__new__(TokenManager)
        manager.db = SimpleNamespace(
            get_token_refresh_config=AsyncMock(return_value=SimpleNamespace(enabled=True, refresh_interval_minutes=120)),
            get_active_tokens=AsyncMock(return_value=[due_token, near_expiry_token, fresh_token]),
        )
        manager._refresh_protocol_token = AsyncMock()
        await manager.run_protocol_refresh_once()
        refreshed_ids = [call.args[0].id for call in manager._refresh_protocol_token.await_args_list]
        self.assertEqual(refreshed_ids, [1, 2])
