from github_service.execution import GitHubTaskExecutionReporter


class FakeStore:
    def task_context(self, task_id):
        assert task_id == "task-1"
        return {
            "installation_id": "654",
            "project_node_id": "PVT_project",
            "project_item_id": "PVTI_item",
            "project_owner": "example-org",
            "project_owner_type": "organization",
            "target_repository": "example/project",
        }


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.readiness = {"status": "READY"}

    def get_repository_ci_readiness(self, repository, installation_id):
        self.calls.append(("readiness", repository, installation_id))
        return self.readiness

    def mark_task_in_progress(self, state, installation_id):
        self.calls.append((state, installation_id))
        return {"updated": True}


def test_execution_reporter_uses_saved_task_mapping():
    github = FakeGitHub()
    report = GitHubTaskExecutionReporter(store=FakeStore(), github=github)

    assert report("task-1") == {
        "started": True,
        "readiness_status": "READY",
        "project_update": {"updated": True},
    }
    assert github.calls == [
        ("readiness", "example/project", 654),
        (
            {
                "installation_id": "654",
                "project_node_id": "PVT_project",
                "project_item_id": "PVTI_item",
                "project_owner": "example-org",
                "project_owner_type": "organization",
                "target_repository": "example/project",
            },
            654,
        ),
    ]


def test_execution_reporter_blocks_and_reports_non_ready_repository():
    github = FakeGitHub()
    github.readiness = {
        "status": "UNKNOWN",
        "error": (
            "CI_READINESS_UNKNOWN: confirm the installation can read "
            "Administration: read."
        ),
    }
    report = GitHubTaskExecutionReporter(store=FakeStore(), github=github)

    assert report("task-1") == {
        "started": False,
        "readiness_status": "UNKNOWN",
        "reason": github.readiness["error"],
    }
    assert len(github.calls) == 1
