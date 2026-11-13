"""GitHub Project reporting for accepted task execution."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol


class ExecutionStore(Protocol):
    def task_context(self, task_id: str) -> dict[str, str] | None: ...


class ExecutionGitHubAPI(Protocol):
    def get_repository_ci_readiness(
        self,
        repository: str,
        installation_id: int,
    ) -> Mapping[str, object]: ...

    def mark_task_in_progress(
        self,
        state: Mapping[str, object],
        installation_id: int,
    ) -> Mapping[str, object]: ...


class GitHubTaskExecutionReporter:
    def __init__(self, *, store: ExecutionStore, github: ExecutionGitHubAPI):
        self._store = store
        self._github = github

    def __call__(self, task_id: str) -> dict[str, object]:
        context = self._store.task_context(task_id)
        if context is None:
            return {"started": False, "reason": "task_mapping_unavailable"}
        try:
            installation_id = int(context["installation_id"])
        except (KeyError, ValueError):
            return {"started": False, "reason": "task_mapping_invalid"}
        if (
            installation_id <= 0
            or not context.get("project_node_id")
            or not context.get("project_item_id")
            or not context.get("project_owner")
            or context.get("project_owner_type") not in {"organization", "user"}
            or not context.get("target_repository")
        ):
            return {"started": False, "reason": "task_mapping_invalid"}
        readiness = self._github.get_repository_ci_readiness(
            context["target_repository"],
            installation_id,
        )
        readiness_status = readiness.get("status")
        if readiness_status != "READY":
            error = readiness.get("error")
            if readiness_status not in {"NOT_CONFIGURED", "UNKNOWN"}:
                readiness_status = "UNKNOWN"
            prefix = f"CI_READINESS_{readiness_status}: "
            if not isinstance(error, str) or not error.startswith(prefix):
                error = (
                    f"{prefix} GitHub returned an invalid readiness result; "
                    "the task is blocked until verification succeeds."
                )
            return {
                "started": False,
                "readiness_status": readiness_status,
                "reason": error,
            }
        project_update = self._github.mark_task_in_progress(
            context,
            installation_id,
        )
        return {
            "started": True,
            "readiness_status": "READY",
            "project_update": dict(project_update),
        }
