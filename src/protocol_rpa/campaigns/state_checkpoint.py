"""Resumable 3-stage pipeline state checkpoint persisted atomically as JSON."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PIPELINE_STAGES = ("prepare", "dialer_sync", "reconcile")


@dataclass
class CampaignCheckpointStore:
    """Tracks resumable 3-stage campaign execution state across restarts."""

    state_path: Path
    state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.state_path = Path(self.state_path)
        self.load()

    def load(self) -> dict[str, Any]:
        """Reads checkpoint state from disk, returning an initialized default on missing/corrupt files."""
        if not self.state_path.exists():
            self.state = {"completed_stages": [], "stage_artifacts": {}, "updated_at": ""}
            return self.state
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                loaded.setdefault("completed_stages", [])
                loaded.setdefault("stage_artifacts", {})
                self.state = loaded
                return self.state
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load checkpoint %s (%s); initializing fresh state", self.state_path, exc)
        self.state = {"completed_stages": [], "stage_artifacts": {}, "updated_at": ""}
        return self.state

    def mark_stage_complete(
        self,
        stage_name: str,
        *,
        artifacts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Records completion of a pipeline stage and persists atomically."""
        if stage_name not in PIPELINE_STAGES:
            raise ValueError(f"Unknown pipeline stage {stage_name!r}; expected {PIPELINE_STAGES}")
        completed = list(self.state.get("completed_stages") or [])
        if stage_name not in completed:
            completed.append(stage_name)
        self.state["completed_stages"] = completed
        stage_artifacts = dict(self.state.get("stage_artifacts") or {})
        stage_artifacts[stage_name] = dict(artifacts or {})
        self.state["stage_artifacts"] = stage_artifacts
        self.state["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        self._save_atomic()
        return dict(self.state)

    def is_stage_complete(self, stage_name: str) -> bool:
        """Returns True if ``stage_name`` has already been completed in the checkpoint."""
        return stage_name in (self.state.get("completed_stages") or [])

    def pending_stages(self) -> list[str]:
        """Returns the ordered list of stages not yet completed."""
        done = set(self.state.get("completed_stages") or [])
        return [stage for stage in PIPELINE_STAGES if stage not in done]

    def reset(self) -> None:
        """Clears checkpoint state on disk for a fresh run."""
        self.state = {"completed_stages": [], "stage_artifacts": {}, "updated_at": ""}
        self._save_atomic()

    def _save_atomic(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_name(f"{self.state_path.name}.tmp")
        tmp_path.write_text(
            json.dumps(self.state, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.state_path)
