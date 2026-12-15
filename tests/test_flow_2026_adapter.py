"""Tests for Flow 2026-12 adapter: Omni 1.2 (3-15s, 360p/720p), frames vs elements,
mediaId reuse, resolution proto mapping, safety classification, and config reload.
"""
import contextlib
import importlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(ROOT / "python" / "flow2api"))

from flow_adapter_2026 import (
    Flow2026ClientMixin,
    Flow2026HandlerMixin,
    classify_public_error,
    register_modern_models,
    request_options_scope,
)
from generation_errors import generation_error
from model_adapter import resolve_model_name
from src.services.flow_client import FlowClient
from src.services.generation_handler import MODEL_CONFIG, GenerationHandler


register_modern_models(MODEL_CONFIG)


class DummyClient(Flow2026ClientMixin, FlowClient):
    pass


class DummyHandler(Flow2026HandlerMixin, GenerationHandler):
    pass


class Omni12AndResolutionTests(unittest.TestCase):
    def test_omni_12_auto_dispatch_durations_and_360p(self):
        for dur in (3, 7, 12, 15):
            req_720 = SimpleNamespace(__pydantic_extra__={"duration": dur, "aspectRatio": "9:16"})
            self.assertEqual(
                resolve_model_name("gflow-omni-1.2-flash", request=req_720, model_config=MODEL_CONFIG),
                f"omni-1.2-flash-{dur}s-portrait",
            )
            req_360 = SimpleNamespace(
                __pydantic_extra__={"duration": dur, "aspectRatio": "16:9", "resolution": "360p"}
            )
            resolved_360 = resolve_model_name("gflow-omni-1.2-flash", request=req_360, model_config=MODEL_CONFIG)
            self.assertEqual(resolved_360, f"omni-1.2-flash-{dur}s-landscape-360p")
            self.assertEqual(MODEL_CONFIG[resolved_360]["model_key"], f"macaron_cookie_t2v_{dur}s_360p")
            self.assertEqual(MODEL_CONFIG[resolved_360]["resolution"], "VIDEO_RESOLUTION_360P")

    def test_resolution_enum_and_proto_slots(self):
        client = DummyClient(None)
        self.assertEqual(client._frontend_video_resolution("360p"), 4)
        self.assertEqual(client._frontend_video_resolution("720p"), 1)
        self.assertEqual(client._frontend_video_resolution("1080p"), 2)
        self.assertEqual(client._frontend_video_resolution("4K"), 3)

        # 360p puts [4] into WN slot; 720p omits WN (None)
        _, arg_360 = client._build_frontend_video_generation_argument(
            project_id="22222222-2222-2222-2222-222222222222",
            prompt="test",
            model_key="macaron_cookie_r2v_8s_360p",
            aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
            recaptcha_token="tok",
            session_id="sess",
            mode="references",
            reference_media_ids=["m1", "m2"],
            resolution="VIDEO_RESOLUTION_360P",
        )
        self.assertEqual(arg_360[0][0][11], [4])

        _, arg_720 = client._build_frontend_video_generation_argument(
            project_id="22222222-2222-2222-2222-222222222222",
            prompt="test",
            model_key="macaron_cookie_i2v_fl_6s",
            aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
            recaptcha_token="tok",
            session_id="sess",
            mode="start_end",
            start_media_id="s1",
            end_media_id="e1",
            resolution="VIDEO_RESOLUTION_720P",
        )
        self.assertIsNone(arg_720[0][0][9])

        _, arg_up360 = client._build_frontend_video_generation_argument(
            project_id="22222222-2222-2222-2222-222222222222",
            prompt="",
            model_key="omni_upsampler_360p",
            aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
            recaptcha_token="tok",
            session_id="sess",
            mode="upsample",
            video_media_id="vid1",
            resolution="VIDEO_RESOLUTION_720P",
        )
        self.assertEqual(arg_up360[0][0][6], 1)


class FramesVsElementsAndMediaReuseTests(unittest.IsolatedAsyncioTestCase):
    def test_frames_and_elements_mode_preparation(self):
        handler = DummyHandler.__new__(DummyHandler)
        base_cfg = MODEL_CONFIG["omni-1.2-flash-8s-portrait"]

        with request_options_scope({"video_mode": "frames"}) as opts:
            cfg_1, imgs_1, err_1 = handler._prepare_video_config_and_images(base_cfg, [b"img1"], opts)
            self.assertIsNone(err_1)
            self.assertEqual(cfg_1["video_type"], "i2v")
            self.assertEqual(cfg_1["model_key"], "macaron_cookie_i2v_8s")
            self.assertEqual(len(imgs_1), 1)

            cfg_2, imgs_2, err_2 = handler._prepare_video_config_and_images(base_cfg, [b"img1", b"img2"], opts)
            self.assertIsNone(err_2)
            self.assertEqual(cfg_2["video_type"], "i2v")
            self.assertEqual(cfg_2["model_key"], "macaron_cookie_i2v_fl_8s")
            self.assertEqual(len(imgs_2), 2)

        # Omni 1.2 at 12s rejects 2-image start+end frames with clear message
        cfg_12s = MODEL_CONFIG["omni-1.2-flash-12s-portrait"]
        with request_options_scope({"video_mode": "frames"}) as opts:
            _, _, err_12 = handler._prepare_video_config_and_images(cfg_12s, [b"a", b"b"], opts)
            self.assertIn("start+end up to 10s", err_12)

        # Elements mode supports up to 10 reference images on Omni 1.2
        with request_options_scope({"video_mode": "elements", "media_ids": [f"mid-{i}" for i in range(6)]}) as opts:
            cfg_el, imgs_el, err_el = handler._prepare_video_config_and_images(cfg_12s, None, opts)
            self.assertIsNone(err_el)
            self.assertEqual(cfg_el["video_type"], "r2v")
            self.assertEqual(cfg_el["model_key"], "macaron_cookie_r2v_12s")
            self.assertEqual(len(imgs_el), 6)

    async def test_upload_image_reuses_sentinel_and_per_request_cache(self):
        client = DummyClient(None)
        with patch.object(FlowClient, "upload_image", AsyncMock(return_value="uploaded-id-1")) as upstream_upload:
            with request_options_scope({"video_mode": "elements", "media_ids": ["existing-id-9"]}):
                self.assertEqual(
                    await client.upload_image("at", b"__GFLOW_MEDIA_ID__:existing-id-9", "IMAGE_ASPECT_RATIO_PORTRAIT"),
                    "existing-id-9",
                )
                upstream_upload.assert_not_awaited()

                first = await client.upload_image("at", b"raw-bytes", "IMAGE_ASPECT_RATIO_PORTRAIT", project_id="p1")
                second = await client.upload_image("at", b"raw-bytes", "IMAGE_ASPECT_RATIO_PORTRAIT", project_id="p1")
                self.assertEqual(first, "uploaded-id-1")
                self.assertEqual(second, "uploaded-id-1")
                upstream_upload.assert_awaited_once()


class SafetyAndConfigReloadTests(unittest.IsolatedAsyncioTestCase):
    def test_granular_public_error_classification(self):
        code, _, status = classify_public_error("PUBLIC_ERROR_SEXUAL_UPLOAD")
        self.assertEqual(code, "gflow_safety_sexual_upload")
        self.assertEqual(status, 400)

        err = generation_error({"error": {"message": "Video failed [PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED]"}})
        self.assertEqual(err["code"], "gflow_safety_prominent_people")
        self.assertEqual(err["status_code"], 422)

        err_non_en = generation_error({"error": {"message": "RPC rejected error=PUBLIC_ERROR_NON_ENGLISH_PROMPT"}})
        self.assertEqual(err_non_en["code"], "gflow_non_english_prompt")
        self.assertEqual(err_non_en["status_code"], 400)

    async def test_handle_update_config_reloads_memory_on_captcha_change(self):
        with contextlib.redirect_stdout(io.StringIO()):
            worker = importlib.import_module("worker")
        service = worker.GFlowService.__new__(worker.GFlowService)
        service.initialize = AsyncMock()
        service.db = SimpleNamespace(
            update_captcha_config=AsyncMock(),
            reload_config_to_memory=AsyncMock(),
        )
        res = await service.handle_update_config({"captcha": {"method": "personal"}})
        self.assertEqual(res, {"success": True})
        service.db.update_captcha_config.assert_awaited_once()
        service.db.reload_config_to_memory.assert_awaited_once()

    def test_upsampled_record_variants_and_submission_diagnostics(self):
        client_cls = DummyClient
        uid = "cb7b0c85-1faa-46af-9e5f-1c9f4a485b77"
        proj = "0bd62c40-04ae-47c4-92cd-20e67858401a"
        self.assertTrue(client_cls._is_media_record_id(uid))
        self.assertTrue(client_cls._is_media_record_id(f"{uid}_upsampled"))
        self.assertTrue(client_cls._is_media_record_id(f"{uid}_720p_upsampled"))
        self.assertTrue(client_cls._is_media_record_id(f"{uid}_1080p_upsampled"))
        self.assertFalse(client_cls._is_media_record_id("not-a-uuid_upsampled"))

        payload = [[[[f"{uid}_720p_upsampled", proj, None, ["status"]]]]]
        normalized = client_cls._normalize_frontend_video_submission(
            payload,
            project_id=proj,
            aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
            model_key="omni_upsampler_360p",
            rpc_id="p0UkFb",
        )
        self.assertEqual(normalized["operations"][0]["name"], f"{uid}_720p_upsampled")
        self.assertEqual(normalized["operations"][0]["mediaName"], f"{uid}_720p_upsampled")

        with self.assertRaises(RuntimeError) as ctx:
            client_cls._normalize_frontend_video_submission(
                [[["PUBLIC_ERROR_UNSAFE_GENERATION"]]],
                project_id=proj,
                aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
                model_key="omni_upsampler_360p",
                rpc_id="p0UkFb",
            )
        self.assertIn("PUBLIC_ERROR_UNSAFE_GENERATION", str(ctx.exception))

    async def test_persistent_upload_cache_and_mixed_frame_media_ids(self):
        import tempfile
        from src.core.database import Database

        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "flow_test.db")
            await db.init_db()
            client = DummyClient(None, db=db)

            with patch.object(FlowClient, "upload_image", AsyncMock(return_value="mid-persisted-1")) as upstream_upload:
                with request_options_scope({"video_mode": "frames"}) as opts1:
                    first = await client.upload_image(
                        "at", b"same-dress-bytes", "VIDEO_ASPECT_RATIO_PORTRAIT", project_id="proj-1", token_id=7
                    )
                    self.assertEqual(first, "mid-persisted-1")
                    self.assertEqual(opts1["uploaded_media"][0]["reused"], False)

                with request_options_scope({"video_mode": "frames"}) as opts2:
                    second = await client.upload_image(
                        "at", b"same-dress-bytes", "IMAGE_ASPECT_RATIO_PORTRAIT", project_id="proj-1", token_id=7
                    )
                    self.assertEqual(second, "mid-persisted-1")
                    self.assertEqual(opts2["uploaded_media"][0]["reused"], True)
                    upstream_upload.assert_awaited_once()

        handler = DummyHandler.__new__(DummyHandler)
        base_cfg = MODEL_CONFIG["omni-1.2-flash-8s-portrait"]
        with request_options_scope({"video_mode": "frames", "end_media_id": "cached-end"}) as opts:
            cfg, imgs, err = handler._prepare_video_config_and_images(base_cfg, [b"fresh-start"], opts)
            self.assertIsNone(err)
            self.assertEqual(cfg["model_key"], "macaron_cookie_i2v_fl_8s")
            self.assertEqual(imgs, [b"fresh-start", b"__GFLOW_MEDIA_ID__:cached-end"])

    async def test_nano_banana_21_thinking_level_mapping_and_validation(self):
        from flow_adapter_2026 import normalize_thinking_level

        self.assertEqual(normalize_thinking_level("minimal"), "minimal")
        self.assertEqual(normalize_thinking_level("alto"), "high")
        self.assertEqual(normalize_thinking_level("Médio"), "medium")
        self.assertEqual(normalize_thinking_level("baixo"), "low")
        self.assertIsNone(normalize_thinking_level("auto"))
        with self.assertRaises(ValueError):
            normalize_thinking_level("extreme")

        client = DummyClient(None)
        with request_options_scope({"thinking_level": "high"}):
            arg_high = client._build_frontend_image_generation_argument(
                project_id="11111111-1111-1111-1111-111111111111",
                prompt="test",
                model_name="BELUGA",
                aspect_ratio="IMAGE_ASPECT_RATIO_PORTRAIT",
                recaptcha_token="tok",
                session_id="sess",
            )[1][0]
        self.assertEqual(len(arg_high), 15)
        self.assertEqual(arg_high[5], "BELUGA")
        self.assertEqual(arg_high[14], 4)

        # Without thinking_level, 14-slot contract stays intact
        with request_options_scope({}):
            arg_default = client._build_frontend_image_generation_argument(
                project_id="11111111-1111-1111-1111-111111111111",
                prompt="test",
                model_name="BELUGA",
                aspect_ratio="IMAGE_ASPECT_RATIO_PORTRAIT",
                recaptcha_token="tok",
                session_id="sess",
            )[1][0]
        self.assertEqual(len(arg_default), 14)

        handler = DummyHandler.__new__(DummyHandler)
        captured = {}

        async def fake_super(token, project_id, model_config, prompt, images, stream, **kwargs):
            captured["model_name"] = model_config["model_name"]
            captured["upsample"] = model_config.get("upsample")
            yield "ok"

        base_21 = MODEL_CONFIG["gemini-3.1-flash-image-portrait-2k"]
        with patch.object(GenerationHandler, "_handle_image_generation", side_effect=fake_super):
            with request_options_scope({"thinking_level": "high"}):
                chunks = [
                    c async for c in handler._handle_image_generation(
                        SimpleNamespace(id=1), "proj-1", base_21, "prompt", None, False
                    )
                ]
        self.assertEqual(chunks, ["ok"])
        self.assertEqual(captured["model_name"], "BELUGA")
        self.assertEqual(captured["upsample"], "UPSAMPLE_IMAGE_RESOLUTION_2K")

        # Reject thinking_level on non-BELUGA image models cleanly
        base_pro = MODEL_CONFIG["gemini-3.0-pro-image-portrait"]
        handler._mark_generation_failed = lambda *args, **kwargs: None
        handler._create_error_response = lambda msg, status_code=400: {"error": msg, "status": status_code}
        with request_options_scope({"thinking_level": "high"}):
            err_chunks = [
                c async for c in handler._handle_image_generation(
                    SimpleNamespace(id=1), "proj-1", base_pro, "prompt", None, False
                )
            ]
        self.assertEqual(err_chunks[0]["status"], 400)
        self.assertIn("gflow-nano-banana-2.1", err_chunks[0]["error"])

    async def test_nano_banana_3_aspects_native_2k_and_batch_count(self):
        import json as _json
        from flow_adapter_2026 import (
            IMAGE_ASPECT_SPECS,
            normalize_image_count,
            request_options_scope,
        )
        from src.services.generation_handler import MODEL_CONFIG, GenerationHandler

        self.assertEqual(normalize_image_count(None), 1)
        self.assertEqual(normalize_image_count(4), 4)
        for bad in (0, 5, -1, "abc", True):
            with self.assertRaises(ValueError):
                normalize_image_count(bad)

        client = DummyClient(None)
        self.assertIn("BELUGA_THINKING_MED", client.CURRENT_IMAGE_MODELS)
        for _, _, flow_enum, proto_int, _ in IMAGE_ASPECT_SPECS:
            self.assertEqual(client._map_frontend_image_aspect_ratio(flow_enum), proto_int)

        with request_options_scope({"thinking_level": "medium", "count": 4}) as opts:
            opts["active_image_resolution"] = "2k"
            arg = client._build_frontend_image_generation_argument(
                project_id="11111111-1111-1111-1111-111111111111",
                prompt="batch test",
                model_name="BELUGA_THINKING_MED",
                aspect_ratio="IMAGE_ASPECT_RATIO_ULTRAWIDE",
                recaptcha_token="tok",
                session_id="sess",
            )
        reqs = arg[1]
        self.assertEqual(len(reqs), 4)
        self.assertEqual(len({r[3] for r in reqs}), 4)
        self.assertEqual(len({r[13] for r in reqs}), 4)
        for r in reqs:
            self.assertEqual(r[4], 10)  # 21:9 ULTRAWIDE
            self.assertEqual(r[5], "BELUGA_THINKING_MED")
            self.assertEqual(r[14], 3)  # medium
            self.assertEqual(r[17], 2)  # native 2k

        # Batch handler emits all 4 images in both non-stream and stream modes.
        handler = DummyHandler.__new__(DummyHandler)
        handler.file_cache = SimpleNamespace(
            download_and_cache=AsyncMock(side_effect=["img1.png", "img2.png", "img3.png", "img4.png"]),
            cache_base64_image=AsyncMock(),
        )
        handler.flow_client = SimpleNamespace(upsample_image=AsyncMock())
        handler._get_base_url = lambda _rs: "/v0/management/plugins/gflow/api"

        async def fake_super_nonstream(token, project_id, model_config, prompt, images, stream, **kwargs):
            opts = kwargs  # unused
            _ = opts
            from flow_adapter_2026 import CURRENT_REQUEST_OPTIONS
            req_opts = CURRENT_REQUEST_OPTIONS.get()
            req_opts["generated_media"] = [
                {"media_id": f"mid-{i}", "url": f"https://flow-content.google/image/mid-{i}"}
                for i in range(1, 5)
            ]
            yield _json.dumps({
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "![Generated Image](https://flow-content.google/image/mid-1)"}, "finish_reason": "stop"}],
            })

        nb3_2k = MODEL_CONFIG["nano-banana-3-ultrawide-2k"]
        with patch.object(GenerationHandler, "_handle_image_generation", side_effect=fake_super_nonstream):
            with request_options_scope({"thinking_level": "high", "count": 4}) as opts:
                chunks = [
                    c async for c in handler._handle_image_generation(
                        SimpleNamespace(id=1, user_paygate_tier="PAYGATE_TIER_ONE"),
                        "proj-1", nb3_2k, "prompt", None, False,
                    )
                ]
        parsed = _json.loads(chunks[0])
        content = parsed["choices"][0]["message"]["content"]
        for i in range(1, 5):
            self.assertIn(f"![Generated Image {i}](", content)
        self.assertEqual([m["media_id"] for m in opts["generated_images"]], ["mid-1", "mid-2", "mid-3", "mid-4"])

    async def test_nzlxg_paygate_tier_decoding_and_free_thinking_guard(self):
        from flow_adapter_2026 import request_options_scope
        from src.services.generation_handler import MODEL_CONFIG

        client = DummyClient(None)
        # Observed free account nzlxg payload: 50 credits, tier=3 (NOT_PAID), sku=8, serviceTier=1 (FREE).
        client._current_rpc = AsyncMock(
            return_value=[50, 3, 8, 1, None, 50, [1796836959, 345431000]]
        )
        free_res = await client.get_credits(google_cookies="SID=fake")
        self.assertEqual(free_res["credits"], 50)
        self.assertEqual(free_res["userPaygateTier"], "PAYGATE_TIER_NOT_PAID")

        # Paid Pro account (tier=1, serviceTier=2) and Ultra (tier=2, serviceTier=3).
        client._current_rpc = AsyncMock(return_value=[910, 1, 1, 2, None, 910])
        pro_res = await client.get_credits(google_cookies="SID=fake")
        self.assertEqual(pro_res["userPaygateTier"], "PAYGATE_TIER_ONE")

        client._current_rpc = AsyncMock(return_value=[6000, 2, 2, 3, None, 6000])
        ultra_res = await client.get_credits(google_cookies="SID=fake")
        self.assertEqual(ultra_res["userPaygateTier"], "PAYGATE_TIER_TWO")

        # Minimal synthetic response preserves backward compatibility.
        client._current_rpc = AsyncMock(return_value=[12])
        legacy_res = await client.get_credits(google_cookies="SID=fake")
        self.assertEqual(legacy_res["userPaygateTier"], "PAYGATE_TIER_ONE")

        # Nano Banana 3 rejects high/low thinking_level when token is known free tier.
        handler = DummyHandler.__new__(DummyHandler)
        handler._mark_generation_failed = lambda *args, **kwargs: None
        handler._create_error_response = lambda msg, status_code=400: {"error": msg, "status": status_code}
        nb3_1k = MODEL_CONFIG["nano-banana-3-portrait"]
        with request_options_scope({"thinking_level": "high"}):
            err_chunks = [
                c async for c in handler._handle_image_generation(
                    SimpleNamespace(id=5, user_paygate_tier="PAYGATE_TIER_NOT_PAID"),
                    "proj-1", nb3_1k, "prompt", None, False,
                )
            ]
        self.assertEqual(err_chunks[0]["status"], 403)
        self.assertIn("paid Google Flow account", err_chunks[0]["error"])

    async def test_ogiZ0b_asb_url_resolution_via_as29s_and_fallback(self):
        from flow_adapter_2026 import request_options_scope

        asb_url = "https://lh3.googleusercontent.com/asb/AEOJRHdemo123"
        cdn_url = "https://flow-content.google/image/mid-asb?Expires=9999999999&Signature=abc"
        payload_20261215 = [
            [
                [
                    "mid-asb",
                    None,
                    "wf-asb",
                    None,
                    None,
                    [None, None, None, None, None, asb_url],
                    [[None, 1, None, None, None, None, 1, "mug", 38, None, None, "wf-asb", None, asb_url], None, [1530, 2720], None, None, [asb_url]],
                ]
            ],
            [["wf-asb", None, None, ["Title"]]],
        ]
        normalized = DummyClient._normalize_frontend_image_generation_response(payload_20261215)
        self.assertEqual(normalized["media"][0]["name"], "mid-asb")
        self.assertEqual(normalized["media"][0]["image"]["generatedImage"]["fifeUrl"], asb_url)

        with self.assertRaisesRegex(RuntimeError, r"no downloadable media \(shape="):
            DummyClient._normalize_frontend_image_generation_response([[], []])
        with self.assertRaisesRegex(RuntimeError, r"PUBLIC_ERROR_UNSAFE_GENERATION"):
            DummyClient._normalize_frontend_image_generation_response([[], [["PUBLIC_ERROR_UNSAFE_GENERATION"]]])

        client = DummyClient(None)
        client._frontend_cookie = AsyncMock(return_value="SID=1")
        client._resolve_flow_frontend_cookie_storage = AsyncMock(return_value="SID=1")
        client._get_recaptcha_token = AsyncMock(return_value=("recap", "b1"))
        client._notify_browser_captcha_request_finished = AsyncMock()
        client._current_rpc = AsyncMock(return_value=payload_20261215)
        client.get_media = AsyncMock(
            side_effect=[
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=[5]"),
                {"image": {"generatedImage": {"fifeUrl": cdn_url}}},
            ]
        )

        with request_options_scope({"active_image_resolution": "1k"}) as opts:
            res, _, _ = await client.generate_image(
                at="",
                project_id="proj-1",
                prompt="mug",
                model_name="BELUGA_THINKING_MED",
                aspect_ratio="IMAGE_ASPECT_RATIO_PORTRAIT",
                token_id=4,
                google_cookies="SID=1",
            )
        self.assertEqual(res["media"][0]["image"]["generatedImage"]["fifeUrl"], cdn_url)
        self.assertEqual(opts["generated_media"][0]["url"], cdn_url)
        self.assertEqual(client.get_media.await_count, 2)

        # Fallback rewrites lh3.googleusercontent.com -> flow.google.com/...=s0 when as29s fails.
        client.get_media = AsyncMock(side_effect=RuntimeError("boom"))
        res_fb, _, _ = await client.generate_image(
            at="",
            project_id="proj-1",
            prompt="mug",
            model_name="BELUGA_THINKING_MED",
            aspect_ratio="IMAGE_ASPECT_RATIO_PORTRAIT",
            token_id=4,
            google_cookies="SID=1",
        )
        self.assertEqual(
            res_fb["media"][0]["image"]["generatedImage"]["fifeUrl"],
            "https://flow.google.com/asb/AEOJRHdemo123=s0",
        )

    def test_should_count_token_error_skips_non_account_failures(self):
        handler = DummyHandler.__new__(DummyHandler)
        for msg in (
            "Flow frontend image RPC returned no downloadable media (shape=[[], []])",
            "Flow frontend RPC rejected: rpc=ogiZ0b, error=PUBLIC_ERROR_MODEL_ACCESS_DENIED",
            "Flow frontend RPC rejected: rpc=ogiZ0b, error=PUBLIC_ERROR_UNSAFE_GENERATION",
        ):
            self.assertFalse(handler._should_count_token_error(RuntimeError(msg)), msg)
        self.assertTrue(handler._should_count_token_error(RuntimeError("Connection reset by peer")))
        self.assertFalse(
            handler._should_count_token_error(RuntimeError("Failed to obtain reCAPTCHA token"))
        )


if __name__ == "__main__":
    unittest.main()
