"""Configuration and persistent workspace identity for mcp-gflow."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import uuid


def _default_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "mcp-gflow"
    return Path.home() / ".local" / "share" / "mcp-gflow"


def _load_or_create_workspace_id(data_dir: Path, override: str | None) -> str:
    if override:
        return str(uuid.UUID(override.strip()))
    state_file = data_dir / "workspace.json"
    if state_file.exists():
        try:
            payload = json.loads(state_file.read_text(encoding="utf-8"))
            raw = str(payload.get("workspace_id") or "").strip()
            if raw:
                return str(uuid.UUID(raw))
        except Exception:
            pass
    workspace_id = str(uuid.uuid4())
    data_dir.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"workspace_id": workspace_id}, indent=2) + "\n",
        encoding="utf-8",
    )
    return workspace_id


@dataclass(frozen=True)
class Settings:
    """Runtime settings for connecting to EasyCPA and saving downloaded media."""

    cpa_base_url: str
    cpa_api_key: str
    workspace_id: str
    data_dir: Path
    output_dir: Path
    db_path: Path
    request_timeout_seconds: float
    download_timeout_seconds: float
    cpa_management_key: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from environment variables and persistent local state."""
        data_dir = Path(os.environ.get("GFLOW_DATA_DIR") or _default_data_dir()).expanduser()
        data_dir.mkdir(parents=True, exist_ok=True)
        output_dir = Path(
            os.environ.get("GFLOW_OUTPUT_DIR") or (data_dir / "outputs")
        ).expanduser()
        output_dir.mkdir(parents=True, exist_ok=True)
        db_path = Path(
            os.environ.get("GFLOW_DB_PATH") or (data_dir / "jobs.db")
        ).expanduser()
        base_url = (
            os.environ.get("GFLOW_CPA_BASE_URL") or "http://127.0.0.1:8317"
        ).rstrip("/")
        api_key = os.environ.get("GFLOW_CPA_API_KEY", "").strip()
        management_key = (
            os.environ.get("GFLOW_CPA_MANAGEMENT_KEY")
            or os.environ.get("EASYCPA_MANAGEMENT_KEY")
            or ""
        ).strip()
        workspace_id = _load_or_create_workspace_id(
            data_dir, os.environ.get("GFLOW_WORKSPACE_ID")
        )
        req_timeout = float(os.environ.get("GFLOW_REQUEST_TIMEOUT", "600"))
        dl_timeout = float(os.environ.get("GFLOW_DOWNLOAD_TIMEOUT", "180"))
        return cls(
            cpa_base_url=base_url,
            cpa_api_key=api_key,
            cpa_management_key=management_key,
            workspace_id=workspace_id,
            data_dir=data_dir,
            output_dir=output_dir,
            db_path=db_path,
            request_timeout_seconds=req_timeout,
            download_timeout_seconds=dl_timeout,
        )
