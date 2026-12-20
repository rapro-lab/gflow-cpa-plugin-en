---
name: gflow-mcp
description: >-
  Generate and edit images, submit/monitor async videos, upscale assets, inspect projects,
  and refresh EasyCPA Google Flow accounts/credits using the `mcp-gflow` MCP server.
  Use whenever an agent needs to call `gflow_*` tools reliably, choose image/video models,
  reuse `media_id`s with `bound_project_id`, preserve C2PA metadata, or run visual frame QA.
---

# Google Flow via `mcp-gflow`

Operational guide for AI agents using the `mcp-gflow` MCP server backed by EasyCPA (`gflow` plugin `v0.2.0+`).

## 1. Environment & Preflight

Before generating media, verify connectivity and active model capabilities:

1. Call `gflow_status()`.
   - Confirms `cpa_base_url`, `workspace_id`, `instance_id`, `cpa_models`, live `capabilities`, `ffmpeg` binaries, and `management_configured`.
   - When `EASYCPA_MANAGEMENT_KEY` (or `GFLOW_CPA_MANAGEMENT_KEY`) is configured in the MCP environment, `gflow_status()` also reports `accounts_summary`.
2. If generation fails due to stale balance, disabled accounts, or session checks:
   - Call `gflow_accounts_list()` to inspect cached credits, tiers, and health.
   - Call `gflow_refresh_credits(auto_enable=True)` to refresh live credits for every account and re-enable accounts whose Google Flow session is valid (or pass `token_id` for a single account).
   - Call `gflow_set_account_enabled(token_id, enabled=...)` to manually toggle an account.
   - If `gflow_refresh_credits` returns `management_key_missing` or `management_auth_failed`, open **GFlow Console → MCP & Agent** in EasyCPA, enter the CPA Management Key at the top, and copy the updated MCP JSON (`EASYCPA_MANAGEMENT_KEY`).

## 2. Workspace Project Binding (`bound_project_id`)

Always prefer binding related image edits, video generations, and upscales to a persistent project:

1. Call `gflow_project_list()` to inspect existing workspace-bound projects.
2. Call `gflow_project_create(name="...", preferred_model="...")` when starting a new batch/session (or `gflow_project_get(project_id=...)` to verify state).
3. Pass `bound_project_id` to `gflow_generate_image`, `gflow_submit_video`, and `gflow_upscale_video`:
   - Keeps generations pinned to the bound Flow project and account.
   - Enables automatic local SHA-256 `media_id` caching in `jobs.db`, avoiding redundant re-uploads when passing the same local image path (`reference_paths` / `image_paths`) repeatedly.

## 3. Image Generation & Editing (`gflow_generate_image`)

Choose the model and parameters matching the task:

| Model | Aspect Ratios | Image Sizes | `thinking_level` | Batch `count` | Max Refs |
|---|---|---|---|---|---|
| `gflow-nano-banana-3` | 14 aspects (`1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `4:5`, `5:4`, `21:9`, `4:1`, `1:4`, `8:1`, `1:8`) | `1K`, `2K` | `low`, `medium`, `high` | `1..4` | 10 |
| `gflow-nano-banana-2.1` | 14 aspects (same as above) | `1K`, `2K` | `minimal`, `low`, `medium`, `high` | `1..4` | 10 |
| `gflow-nano-banana-pro` | `1:1`, `16:9`, `9:16`, `4:3`, `3:4` | `1K`, `2K` | — | `1..4` | 10 |
| `gflow-nano-banana-2-lite` | `1:1`, `16:9`, `9:16`, `4:3`, `3:4` | `1K`, `2K` | — | `1..4` | 10 |

- Pass up to 10 combined references (`reference_paths` + `reference_media_ids`). Prefer `reference_media_ids` when reusing an already-uploaded Flow asset.
- `count` (`1..4`) generates multiple variations in a single call and returns `images: [{media_id, path, byte_size, sha256, remote_url}, ...]`.
- Do not pass `thinking_level="minimal"` on `gflow-nano-banana-3`, or `thinking_level` on `pro`/`2-lite`.

## 4. Async Video Pipeline (`gflow_submit_video` + `gflow_wait_job`)

Video generation runs asynchronously in `jobs.db` so MCP tool calls never time out:

| Model | Durations | Resolutions | `video_mode` | Reference Rules |
|---|---|---|---|---|
| `gflow-omni-1.2-flash` *(default)* | `3..15`s | `360p`, `720p` | `auto`, `text`, `frames`, `elements` | `frames`: 1 start or 2 start+end images (2 frames capped at `10`s); `elements`: up to 10 refs |
| `gflow-omni-1.1-flash` | `4`, `6`, `8`, `10`s | `720p` | `auto`, `text`, `elements` | up to 3 refs |
| `gflow-veo-3.1-lite` | `4`, `6`, `8`s | `720p` | `auto`, `text`, `frames`, `elements` | `frames`: max 2; `elements`: max 2 (max 3 for `8`s) |

Recommended flow:
1. Submit with `gflow_submit_video(...)` -> receives `job_id`.
2. Poll with `gflow_wait_job(job_id, timeout_seconds=180)` (max `600`s) or check via `gflow_job_status(job_id)` / `gflow_list_jobs(status=..., kind=...)` / cancel via `gflow_cancel_job(job_id)`.
3. Draft fast at `resolution="360p"` when iterating, then upscale approved clips or generate directly at `720p`.

## 5. Upscaling, Downloads & Visual QA

- **Upscale (`gflow_upscale_video`):** pass `video_media_id` and `target` (`"720p"` via `omni_upsampler_360p`, `"1080p"`, or `"4k"`), optionally with `bound_project_id` and `wait=True` / `gflow_wait_job`.
- **Raw Downloads (`gflow_download_asset`):** downloads directly from Flow/`/tmp/...` URLs preserving original MP4/image bytes and C2PA/SynthID metadata (never re-encode to "strip" provenance).
- **Visual QA (`gflow_extract_qa_frames`):** extracts still PNG frames via `ffmpeg` (`default timestamps [0, 2, 4, 5, 6, 8, 10]` + tail frame) alongside stream metadata (`duration`, resolution, `has_audio`) for visual inspection before accepting a clip.
