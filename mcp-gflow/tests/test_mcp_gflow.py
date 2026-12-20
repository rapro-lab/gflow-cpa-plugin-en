"""Unit tests for mcp-gflow client, job store, media tools, and MCP runtime."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from mcp_gflow.config import Settings
from mcp_gflow.cpa_client import (
    CPAClient,
    CPAControlError,
    CPAGenerationError,
    CPAManagementError,
    extract_media_from_text,
    validate_video_request,
)
from mcp_gflow.jobs import JobStore
from mcp_gflow.server import GFlowRuntime, create_mcp_server


PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


class MockCPAApp:
    """In-memory ASGI-like httpx MockTransport simulating EasyCPA + flow-content."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.management_key = "mgmt-secret"
        self.tokens = [
            {
                "id": 1,
                "email": "rob***k01@gmail.com",
                "is_active": False,
                "credits": 250,
                "user_paygate_tier": "PAYGATE_TIER_ONE",
            },
            {
                "id": 2,
                "email": "rob***adx@gmail.com",
                "is_active": False,
                "credits": 100,
                "user_paygate_tier": "FREE",
            },
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content.decode("utf-8"))
            except Exception:
                body = None
        self.requests.append((request.method, str(request.url), body))

        url = str(request.url)
        if "/v0/management/plugins/gflow/api/" in url:
            auth = request.headers.get("authorization", "")
            if auth != f"Bearer {self.management_key}":
                return httpx.Response(401, json={"error": "unauthorized"})
            if request.method == "GET" and url.endswith("/api/status"):
                return httpx.Response(
                    200,
                    json={
                        "plugin_version": "0.2.0",
                        "total_tokens": len(self.tokens),
                        "enabled_tokens": sum(1 for t in self.tokens if t["is_active"]),
                        "verified_tokens": 1,
                        "cached_credits": sum(t["credits"] for t in self.tokens),
                    },
                )
            if request.method == "GET" and url.endswith("/api/tokens"):
                return httpx.Response(200, json={"tokens": list(self.tokens), "total": len(self.tokens)})
            if request.method == "PUT" and url.endswith("/api/tokens"):
                assert body is not None
                tid = int(body["token_id"])
                enabled = bool(body["enabled"])
                for t in self.tokens:
                    if t["id"] == tid:
                        t["is_active"] = enabled
                return httpx.Response(200, json={"success": True, "token_id": tid, "is_active": enabled})
            if request.method == "POST" and url.endswith("/api/refresh"):
                assert body is not None
                tid = int(body["token_id"])
                if tid == 2:
                    return httpx.Response(
                        401,
                        json={
                            "success": False,
                            "error": {
                                "code": "gflow_session_expired",
                                "message": "Google did not accept the stored GFlow session",
                            },
                        },
                    )
                for t in self.tokens:
                    if t["id"] == tid:
                        t["credits"] = 420
                return httpx.Response(200, json={"success": True, "credits": 420})

        if request.method == "GET" and url.endswith("/v1/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gflow-nano-banana-pro"},
                        {"id": "gflow-omni-1.2-flash"},
                        {"id": "gflow-project-control"},
                    ]
                },
            )

        if request.method == "GET" and url.startswith("https://flow-content.google/video/"):
            return httpx.Response(
                200,
                content=b"ABS_FLOW_VIDEO_BYTES",
                headers={"content-type": "video/mp4"},
            )

        if request.method == "GET" and url.endswith("/tmp/synthetic-video.mp4"):
            return httpx.Response(
                200,
                content=b"FAKE_MP4_C2PA_BYTES",
                headers={"content-type": "video/mp4"},
            )

        if request.method == "GET" and url.endswith("/tmp/synthetic-image.png"):
            return httpx.Response(
                200,
                content=PNG_1X1,
                headers={"content-type": "image/png"},
            )

        if request.method == "POST" and url.endswith("/v1/chat/completions"):
            assert body is not None
            model = body.get("model")
            if model == "gflow-project-control":
                cmd = json.loads(body["messages"][0]["content"])
                op = cmd["op"]
                if op == "capabilities":
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {
                                        "content": json.dumps(
                                            {
                                                "version": 1,
                                                "instanceId": "inst-uuid-1",
                                                "workspaceId": cmd["workspaceId"],
                                                "projectBinding": True,
                                                "models": [{"id": "gflow-omni-1.2-flash"}],
                                            }
                                        )
                                    }
                                }
                            ]
                        },
                    )
                if op == "projects.get":
                    if cmd["projectId"] == "missing":
                        return httpx.Response(
                            200,
                            json={
                                "choices": [
                                    {
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "version": 1,
                                                    "error": {
                                                        "code": "project_not_found",
                                                        "message": "Unknown project",
                                                        "status_code": 404,
                                                    },
                                                }
                                            )
                                        }
                                    }
                                ]
                            },
                        )
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {
                                        "content": json.dumps(
                                            {
                                                "version": 1,
                                                "instanceId": "inst-uuid-1",
                                                "workspaceId": cmd["workspaceId"],
                                                "project": {
                                                    "id": cmd["projectId"],
                                                    "flowProjectId": "flow-proj-999",
                                                    "instanceId": "inst-uuid-1",
                                                    "state": "ready",
                                                },
                                            }
                                        )
                                    }
                                }
                            ]
                        },
                    )

            if model in {"gflow-nano-banana-pro", "gflow-nano-banana-2.1", "gflow-nano-banana-3"}:
                req_count = int(body.get("count") or 1)
                if req_count > 1:
                    md = "\n".join(f"![Generated Image {i}](/tmp/synthetic-image.png)" for i in range(1, req_count + 1))
                    return httpx.Response(
                        200,
                        json={
                            "choices": [{"message": {"content": md}}],
                            "gflow_media": {
                                "type": "image",
                                "media_id": "img-media-1",
                                "project_id": "flow-proj-999",
                                "images": [{"media_id": f"img-media-{i}"} for i in range(1, req_count + 1)],
                            },
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": "<img src='/tmp/synthetic-image.png' />"
                                }
                            }
                        ],
                        "gflow_media": {
                            "type": "image",
                            "media_id": "img-media-123",
                            "project_id": "flow-proj-999",
                        },
                    },
                )

            if model == "gflow-omni-1.2-flash":
                prompt_text = ""
                for part in body["messages"][0]["content"]:
                    if part.get("type") == "text":
                        prompt_text = part.get("text", "")
                if "SAFETY_FAIL" in prompt_text:
                    sse = (
                        "data: "
                        + json.dumps(
                            {
                                "error": {
                                    "code": "gflow_safety_output",
                                    "message": "Blocked by safety filter [PUBLIC_ERROR_UNSAFE_GENERATION]",
                                    "status_code": 422,
                                }
                            }
                        )
                        + "\n\n"
                    )
                    return httpx.Response(
                        200,
                        content=sse.encode("utf-8"),
                        headers={"content-type": "text/event-stream"},
                    )
                uploaded_entries = []
                import base64
                import hashlib

                for idx, part in enumerate(body["messages"][0]["content"]):
                    if part.get("type") == "image_url":
                        url_val = str((part.get("image_url") or {}).get("url") or "")
                        if ";base64," in url_val:
                            raw = base64.b64decode(url_val.split(";base64,", 1)[1])
                            digest = hashlib.sha256(raw).hexdigest()
                            uploaded_entries.append(
                                {
                                    "sha256": digest,
                                    "media_id": f"uploaded-mid-{idx}-{digest[:6]}",
                                    "project_id": body.get("gflow_project_id") or "",
                                    "reused": False,
                                }
                            )
                comment = (
                    f"\n<!-- gflow_uploaded_media:{json.dumps(uploaded_entries)} -->"
                    if uploaded_entries
                    else ""
                )
                chunks = [
                    {"gflow_progress": {"stage": "polling", "percent": 45}},
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "<video src='/tmp/synthetic-video.mp4' data-media-id='vid-media-456' controls></video>"
                                    + comment
                                }
                            }
                        ]
                    },
                ]
                sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                return httpx.Response(
                    200,
                    content=sse.encode("utf-8"),
                    headers={"content-type": "text/event-stream"},
                )

            if model == "gflow-upscale-360p-to-720p":
                chunk = {
                    "choices": [
                        {
                            "delta": {
                                "content": "<video src='/tmp/synthetic-video.mp4' data-media-id='vid-media-456_720p_upsampled' data-source-media-id='vid-media-456' controls></video>"
                            }
                        }
                    ]
                }
                sse = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
                return httpx.Response(
                    200,
                    content=sse.encode("utf-8"),
                    headers={"content-type": "text/event-stream"},
                )

        return httpx.Response(404, json={"error": {"message": f"Unhandled {url}"}})


class McpGFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.settings = Settings(
            cpa_base_url="http://127.0.0.1:8317",
            cpa_api_key="test-key",
            workspace_id="11111111-1111-4111-8111-111111111111",
            data_dir=root,
            output_dir=root / "outputs",
            db_path=root / "jobs.db",
            request_timeout_seconds=30.0,
            download_timeout_seconds=30.0,
        )
        self.mock_app = MockCPAApp()
        self.transport = httpx.MockTransport(self.mock_app.handler)
        self.client = CPAClient(self.settings, transport=self.transport)
        self.jobs = JobStore(self.settings.db_path)
        self.runtime = GFlowRuntime(
            settings=self.settings, client=self.client, jobs=self.jobs
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_validation_and_media_extraction(self):
        validate_video_request(
            model="gflow-omni-1.2-flash",
            video_mode="frames",
            duration=10,
            resolution="360p",
            ref_count=2,
        )
        with self.assertRaises(ValueError):
            validate_video_request(
                model="gflow-omni-1.2-flash",
                video_mode="frames",
                duration=12,
                resolution="360p",
                ref_count=2,
            )
        with self.assertRaises(ValueError):
            validate_video_request(
                model="gflow-omni-1.1-flash",
                video_mode="elements",
                duration=8,
                resolution="360p",
                ref_count=1,
            )

        vid = extract_media_from_text(
            "<video src='https://flow-content.google/video/abc-123_720p_upsampled?x=1' "
            "data-media-id='abc-123_720p_upsampled' data-source-media-id='abc-123'></video>"
        )
        self.assertIsNotNone(vid)
        assert vid is not None
        self.assertEqual(vid.kind, "video")
        self.assertEqual(vid.media_id, "abc-123_720p_upsampled")
        self.assertEqual(vid.source_media_id, "abc-123")

    async def test_status_control_and_generate_image_with_bound_project(self):
        st = await self.runtime.status()
        self.assertEqual(st["instance_id"], "inst-uuid-1")
        self.assertIn("gflow-omni-1.2-flash", st["cpa_models"])

        ref_file = Path(self.tmpdir.name) / "avatar.png"
        ref_file.write_bytes(PNG_1X1)
        res = await self.runtime.generate_image(
            prompt="model wearing black ribbed midi dress",
            reference_paths=[str(ref_file)],
            reference_media_ids=["existing-dress-id"],
            bound_project_id="22222222-2222-4222-8222-222222222222",
        )
        self.assertEqual(res["media_id"], "img-media-123")
        self.assertEqual(Path(res["path"]).read_bytes(), PNG_1X1)
        last_post = [r for r in self.mock_app.requests if r[0] == "POST"][-1][2]
        assert last_post is not None
        self.assertEqual(last_post["media_ids"], ["existing-dress-id"])
        self.assertEqual(last_post["gflow_project_id"], "flow-proj-999")

        with self.assertRaises(CPAControlError):
            await self.runtime.project_get(project_id="missing")

    async def test_submit_wait_upscale_and_safety_failure(self):
        job = await self.runtime.submit_video(
            prompt="model turns right smoothly",
            model="gflow-omni-1.2-flash",
            video_mode="frames",
            duration=6,
            resolution="360p",
            media_ids=["img-media-123"],
        )
        finished = await self.runtime.wait_job(job["job_id"], timeout_seconds=10)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["media_id"], "vid-media-456")
        self.assertEqual(Path(finished["local_path"]).read_bytes(), b"FAKE_MP4_C2PA_BYTES")

        upscaled = await self.runtime.upscale_video(
            video_media_id="vid-media-456",
            target="720p",
            wait=True,
            wait_timeout_seconds=10,
        )
        self.assertEqual(upscaled["status"], "completed")
        self.assertEqual(upscaled["media_id"], "vid-media-456_720p_upsampled")
        self.assertEqual(upscaled["source_media_id"], "vid-media-456")

        fail_job = await self.runtime.submit_video(
            prompt="SAFETY_FAIL trigger",
            model="gflow-omni-1.2-flash",
            video_mode="text",
            duration=4,
            resolution="360p",
        )
        failed = await self.runtime.wait_job(fail_job["job_id"], timeout_seconds=10)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "gflow_safety_output")

        mcp = create_mcp_server(self.runtime)
        tools = await mcp.list_tools()
        self.assertGreaterEqual(len(tools), 14)

    async def test_extract_qa_frames_with_ffmpeg(self):
        sample_mp4 = Path(
            r"C:\Users\amarober\.gemini\antigravity-cli\brain\cdd71389-82c8-4d6e-bc13-d2920e9e18cc\scratch\cpa_v020_3s_360p.mp4"
        )
        if not sample_mp4.is_file():
            self.skipTest("Sample 3s MP4 fixture not present")
        qa = await self.runtime.extract_qa_frames(
            video_path=str(sample_mp4),
            timestamps=[0.0, 1.5, 2.5, 8.0],
            output_dir=str(Path(self.tmpdir.name) / "qa_frames"),
        )
        self.assertEqual(qa["video"]["width"], 360)
        self.assertEqual(qa["video"]["height"], 640)
        frame_paths = [Path(f["path"]) for f in qa["frames"]]
        self.assertGreaterEqual(len(frame_paths), 3)
        for fp in frame_paths:
            self.assertTrue(fp.is_file())

    async def test_download_asset_absolute_https_url_without_base_url(self):
        saved = await self.runtime.download_asset(
            url="https://flow-content.google/video/cb7b0c85_720p_upsampled?Expires=123",
            filename_stem="abs-upscaled",
        )
        self.assertEqual(Path(saved["path"]).read_bytes(), b"ABS_FLOW_VIDEO_BYTES")
        self.assertTrue(saved["path"].endswith(".mp4"))

        # Also test download_asset without injected MockTransport on real httpx client construction
        real_client = CPAClient(self.settings)
        self.assertIsNone(real_client._transport)

    def test_startup_cleanup_preserves_live_pid_and_marks_dead_pid(self):
        live_job = self.jobs.create_job(kind="video", model="gflow-omni-1.2-flash")
        dead_job = self.jobs.create_job(kind="video", model="gflow-omni-1.2-flash")
        with self.jobs._connect() as conn:
            conn.execute(
                "UPDATE jobs SET owner_pid = 99999999 WHERE job_id = ?",
                (dead_job["job_id"],),
            )
        cleaned = self.jobs.mark_interrupted_on_startup()
        self.assertEqual(cleaned, 1)
        self.assertEqual(self.jobs.get_job(live_job["job_id"])["status"], "queued")
        self.assertEqual(self.jobs.get_job(dead_job["job_id"])["status"], "failed")
        self.assertEqual(self.jobs.get_job(dead_job["job_id"])["error_code"], "server_restarted")

    async def test_local_image_sha256_reuse_across_bound_project_calls(self):
        img1 = Path(self.tmpdir.name) / "start.png"
        img2 = Path(self.tmpdir.name) / "end.png"
        img1.write_bytes(PNG_1X1)
        img2.write_bytes(PNG_1X1 + b"\x00")
        bound_id = "22222222-2222-4222-8222-222222222222"

        # 1st video run uploads both local files and caches their returned media_ids
        j1 = await self.runtime.submit_video(
            prompt="run 1",
            model="gflow-omni-1.2-flash",
            video_mode="frames",
            duration=6,
            resolution="360p",
            image_paths=[str(img1), str(img2)],
            bound_project_id=bound_id,
        )
        done1 = await self.runtime.wait_job(j1["job_id"], timeout_seconds=10)
        self.assertEqual(done1["status"], "completed")
        self.assertEqual(len(done1["uploaded_media"]), 2)
        mid1 = done1["uploaded_media"][0]["media_id"]
        mid2 = done1["uploaded_media"][1]["media_id"]

        # 2nd video run with exact same local paths reuses start_media_id & end_media_id with zero image_url parts
        j2 = await self.runtime.submit_video(
            prompt="run 2",
            model="gflow-omni-1.2-flash",
            video_mode="frames",
            duration=6,
            resolution="360p",
            image_paths=[str(img1), str(img2)],
            bound_project_id=bound_id,
        )
        done2 = await self.runtime.wait_job(j2["job_id"], timeout_seconds=10)
        self.assertEqual(done2["status"], "completed")
        self.assertEqual(done2["params"]["start_media_id"], mid1)
        self.assertEqual(done2["params"]["end_media_id"], mid2)
        self.assertEqual(done2["params"]["reused_media_ids"], [mid1, mid2])
        last_post = [r for r in self.mock_app.requests if r[0] == "POST" and r[2].get("model") == "gflow-omni-1.2-flash"][-1][2]
        assert last_post is not None
        self.assertEqual(last_post["start_media_id"], mid1)
        self.assertEqual(last_post["end_media_id"], mid2)
        self.assertFalse(any(p.get("type") == "image_url" for p in last_post["messages"][0]["content"]))

    async def test_nano_banana_21_thinking_level_forwarding_and_validation(self):
        res = await self.runtime.generate_image(
            prompt="model wearing black dress",
            model="gflow-nano-banana-2.1",
            image_size="2K",
            thinking_level="alto",
            bound_project_id="22222222-2222-4222-8222-222222222222",
        )
        self.assertEqual(res["thinking_level"], "high")
        last_post = [r for r in self.mock_app.requests if r[0] == "POST" and r[2].get("model") == "gflow-nano-banana-2.1"][-1][2]
        assert last_post is not None
        self.assertEqual(last_post["thinking_level"], "high")
        self.assertEqual(last_post["image_size"], "2K")

        with self.assertRaises(ValueError):
            await self.runtime.generate_image(
                prompt="invalid model for thinking",
                model="gflow-nano-banana-pro",
                thinking_level="high",
            )
        with self.assertRaises(ValueError):
            await self.runtime.generate_image(
                prompt="invalid level",
                model="gflow-nano-banana-2.1",
                thinking_level="ultra",
            )

    async def test_nano_banana_3_extended_aspects_and_batch_count(self):
        out_dir = self.settings.output_dir / "batch-custom"
        res = await self.runtime.generate_image(
            prompt="editorial portrait variations",
            model="gflow-nano-banana-3",
            aspect_ratio="4:5",
            image_size="2K",
            thinking_level="médio",
            count=4,
            save_path=str(out_dir / "shot.png"),
            bound_project_id="22222222-2222-4222-8222-222222222222",
        )
        self.assertEqual(res["count"], 4)
        self.assertEqual(res["aspect_ratio"], "4:5")
        self.assertEqual(res["thinking_level"], "medium")
        self.assertEqual(len(res["images"]), 4)
        self.assertEqual([item["media_id"] for item in res["images"]], ["img-media-1", "img-media-2", "img-media-3", "img-media-4"])
        for idx, item in enumerate(res["images"], 1):
            p = Path(item["path"])
            self.assertTrue(p.is_file())
            self.assertEqual(p.name, f"shot-{idx}.png")
        last_post = [r for r in self.mock_app.requests if r[0] == "POST" and r[2].get("model") == "gflow-nano-banana-3"][-1][2]
        assert last_post is not None
        self.assertEqual(last_post["count"], 4)
        self.assertEqual(last_post["aspect_ratio"], "4:5")
        self.assertEqual(last_post["thinking_level"], "medium")

        # Validation guards: count 1..4, minimal unsupported on NB3, extended aspects rejected on Pro
        for bad_count in (0, 5):
            with self.assertRaises(ValueError):
                await self.runtime.generate_image(prompt="bad count", model="gflow-nano-banana-3", count=bad_count)
        with self.assertRaises(ValueError):
            await self.runtime.generate_image(prompt="bad think", model="gflow-nano-banana-3", thinking_level="minimal")
        with self.assertRaises(ValueError):
            await self.runtime.generate_image(prompt="bad aspect", model="gflow-nano-banana-pro", aspect_ratio="21:9")

    async def test_extract_qa_frames_uses_devnull_stdin_nostdin_and_timeout(self):
        from unittest.mock import patch
        from mcp_gflow import media_tools

        seen_calls = []

        class FakeProc:
            def __init__(self, args, hang=False):
                self.args = args
                self.hang = hang
                self.returncode = None if hang else 0
                self.killed = False

            async def communicate(self):
                if self.hang:
                    await asyncio.sleep(5)
                if "-show_entries" in self.args:
                    return (
                        json.dumps({
                            "format": {"duration": "4.0", "size": "1234"},
                            "streams": [{"codec_type": "video", "width": 720, "height": 1280, "codec_name": "h264", "r_frame_rate": "24/1"}],
                        }).encode(),
                        b"",
                    )
                out_path = Path(self.args[-1])
                out_path.write_bytes(PNG_1X1)
                return (b"", b"")

            def kill(self):
                self.killed = True
                self.hang = False
                self.returncode = -9

        async def fake_exec(*args, **kwargs):
            seen_calls.append((args, kwargs))
            return FakeProc(args)

        video = Path(self.tmpdir.name) / "sample.mp4"
        video.write_bytes(b"MP4")
        with patch.object(media_tools.asyncio, "create_subprocess_exec", side_effect=fake_exec):
            res1, res2 = await asyncio.gather(
                self.runtime.extract_qa_frames(
                    video_path=str(video),
                    timestamps=[0.0, 2.0],
                    output_dir=str(Path(self.tmpdir.name) / "qa1"),
                ),
                self.runtime.extract_qa_frames(
                    video_path=str(video),
                    timestamps=[0.0, 2.0],
                    output_dir=str(Path(self.tmpdir.name) / "qa2"),
                ),
            )
        self.assertEqual(len(res1["frames"]), 3)  # 0.0, 2.0, 3.9 tail
        self.assertEqual(len(res2["frames"]), 3)
        self.assertTrue(all(kw.get("stdin") is asyncio.subprocess.DEVNULL for _, kw in seen_calls))
        ffmpeg_calls = [args for args, _ in seen_calls if "-frames:v" in args]
        self.assertEqual(len(ffmpeg_calls), 6)
        self.assertTrue(all("-nostdin" in args for args in ffmpeg_calls))

        hung_proc = FakeProc(("ffmpeg",), hang=True)

        async def fake_hung_exec(*args, **kwargs):
            return hung_proc

        with patch.object(media_tools.asyncio, "create_subprocess_exec", side_effect=fake_hung_exec):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await media_tools._run_subprocess("ffmpeg", timeout_seconds=0.05, label="ffmpeg")
        self.assertTrue(hung_proc.killed)

    async def test_management_key_accounts_refresh_and_status(self):
        import os
        from dataclasses import replace
        from unittest.mock import patch

        with patch.dict(os.environ, {"EASYCPA_MANAGEMENT_KEY": "mgmt-from-env", "GFLOW_DATA_DIR": self.tmpdir.name}, clear=False):
            env_settings = Settings.from_env()
            self.assertEqual(env_settings.cpa_management_key, "mgmt-from-env")

        # Without management key: status works cleanly and management calls fail fast
        st_no_key = await self.runtime.status()
        self.assertFalse(st_no_key["management_configured"])
        with self.assertRaises(CPAManagementError) as ctx:
            await self.runtime.accounts_list()
        self.assertEqual(ctx.exception.code, "management_key_missing")

        # With invalid management key: status preserves connectivity and reports management_error
        bad_runtime = GFlowRuntime(
            settings=replace(self.settings, cpa_management_key="wrong-key"),
            client=CPAClient(replace(self.settings, cpa_management_key="wrong-key"), transport=self.transport),
            jobs=self.jobs,
        )
        st_bad = await bad_runtime.status()
        self.assertTrue(st_bad["management_configured"])
        self.assertEqual(st_bad["management_error"]["code"], "management_auth_failed")

        # With valid management key: full status, account listing, refresh all + auto_enable, toggle
        mgmt_settings = replace(self.settings, cpa_management_key="mgmt-secret")
        mgmt_runtime = GFlowRuntime(
            settings=mgmt_settings,
            client=CPAClient(mgmt_settings, transport=self.transport),
            jobs=self.jobs,
        )
        st_ok = await mgmt_runtime.status()
        self.assertEqual(st_ok["accounts_summary"]["total_tokens"], 2)
        self.assertEqual(st_ok["accounts_summary"]["cached_credits"], 350)

        listed = await mgmt_runtime.accounts_list()
        self.assertEqual(listed["total"], 2)

        refreshed = await mgmt_runtime.refresh_credits(auto_enable=True)
        self.assertEqual(refreshed["total"], 2)
        self.assertEqual(refreshed["refreshed"], 1)
        self.assertEqual(refreshed["enabled"], 1)
        self.assertEqual(refreshed["failed"], 1)
        self.assertEqual(refreshed["accounts"][0]["credits"], 420)
        self.assertTrue(refreshed["accounts"][0]["enabled"])
        self.assertEqual(refreshed["accounts"][1]["error"]["code"], "gflow_session_expired")

        disabled = await mgmt_runtime.set_account_enabled(token_id=1, enabled=False)
        self.assertFalse(disabled["is_active"])


if __name__ == "__main__":
    unittest.main()
