# mcp-gflow

Dedicated MCP server for **Google Flow** backed by EasyCPA (`gflow` plugin `v0.2.0+`).

## Features

- **Async job queue** (`jobs.db` SQLite) so long video generations (`3–15s`) and upscales never hit MCP tool call timeouts.
- **Full Omni 1.2 / 1.1 Flash & Veo 3.1 Lite support**: explicit `video_mode` (`text`, `frames`, `elements`), `3–15s` duration validation, `360p`/`720p`, up to 10 local reference files or reused `media_ids`.
- **Nano Banana image generation & editing** (`1K`/`2K`/`4K`) with up to 10 references.
- **Upscaling**: `720p` (`omni_upsampler_360p`), `1080p`, and `4k`.
- **C2PA & SynthID preservation**: downloads raw asset bytes without re-encoding or stripping metadata.
- **Visual QA helper**: `gflow_extract_qa_frames` probes MP4 streams with `ffprobe` and extracts PNG frames via `ffmpeg`.
- **Dual transport**: `--transport stdio` (Antigravity / Claude Code) and `--transport streamable-http` (`orca bot tools add`).

## Environment Variables

- `GFLOW_CPA_BASE_URL` (default `http://127.0.0.1:8317`)
- `GFLOW_CPA_API_KEY` (EasyCPA API key, sent as `Authorization: Bearer ...`)
- `EASYCPA_MANAGEMENT_KEY` or `GFLOW_CPA_MANAGEMENT_KEY` (optional EasyCPA Management Center key, enables `gflow_accounts_list`, `gflow_refresh_credits`, `gflow_set_account_enabled`, and account totals in `gflow_status`)
- `GFLOW_WORKSPACE_ID` (optional UUID; auto-generated and persisted in `GFLOW_DATA_DIR/workspace.json`)
- `GFLOW_DATA_DIR` (default `%LOCALAPPDATA%/mcp-gflow`)
- `GFLOW_OUTPUT_DIR` (default `<GFLOW_DATA_DIR>/outputs`)

## Usage

```bash
pip install -e .
mcp-gflow --transport stdio
# or HTTP endpoint for Orca bots:
mcp-gflow --transport streamable-http --host 127.0.0.1 --port 8765
```

## Agent Skill

A reusable agent skill documenting model limits, `bound_project_id` media reuse, async video polling, upscaling, visual QA, and credit recovery is included at [`skills/gflow-mcp/SKILL.md`](skills/gflow-mcp/SKILL.md).
