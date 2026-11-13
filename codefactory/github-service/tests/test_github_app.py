import json
from base64 import b64encode
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from jsonschema import Draft202012Validator
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from githubkit._httpx import httpx
from github_service.events import (
    GitHubEventNormalizer,
    GitHubWebhook,
    ProjectEventConfig,
)
from github_service.github_app import (
    GitHubAppClient,
    _workflow_applies_to_default_pr_base,
)
from github_service.webhook_service import WebhookService


def _client(tmp_path, transport):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_path = tmp_path / "app-key.pem"
    key_path.write_bytes(pem)
    client = GitHubAppClient(
        app_id=321,
        private_key_path=key_path,
        transport=transport,
    )
    return client, public_key


def _assert_event_matches_contract(event):
    schema_path = (
        Path(__file__).resolve().parents[2]
        / f"contracts/events/v1/{event['event_type']}.json"
    )
    schema = json.loads(schema_path.read_text())
    Draft202012Validator(schema).validate(event)


def _normalize_and_validate_queued_event(webhook, api):
    class FakeStore:
        def __init__(self):
            self.events = []

        def claim_delivery(self, _delivery_id):
            return "claimed"

        def complete_delivery(self, _delivery_id, _response):
            return None

        def fail_delivery(self, _delivery_id):
            return None

        def enqueue_events(self, _delivery_id, events):
            self.events = list(events)
            return [f"event-{index}" for index, _event in enumerate(events, 1)]

        def task_for_pull_request(self, _repository, _pull_request_number):
            return "PVTI_item"

        def task_context(self, _task_id):
            return {"installation_id": str(webhook.installation_id)}

    store = FakeStore()
    normalizer = GitHubEventNormalizer(api, ProjectEventConfig())
    response = WebhookService(store=store, normalize_event=normalizer).handle(webhook)

    assert response["status"] == "queued"
    assert len(store.events) == 1
    event = store.events[0]
    assert event["webhook_delivery_id"] == webhook.delivery_id
    _assert_event_matches_contract(event)
    return event


def test_app_auth_project_status_update_and_latest_ci_results(tmp_path):
    requests = []
    project_status = {"name": "Ready", "optionId": "option-ready"}
    project_updates = []
    public_key = None

    def handle(request):
        requests.append(request)
        assert request.headers["Accept"] == "application/vnd.github+json"
        assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
        if request.url.path == "/app/installations/654/access_tokens":
            app_jwt = request.headers["Authorization"].removeprefix("Bearer ")
            claims = jwt.decode(app_jwt, public_key, algorithms=["RS256"])
            assert claims["iss"] == "321"
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )

        assert request.headers["Authorization"] == "token installation-token"
        if request.url.path == "/graphql":
            body = json.loads(request.content)
            if "query($itemId" in body["query"]:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "node": {
                                "id": "PVTI_item",
                                "isArchived": False,
                                "project": {
                                    "id": "PVT_project",
                                    "owner": {
                                        "__typename": "Organization",
                                        "login": "example-org",
                                    },
                                    "fields": {
                                        "nodes": [
                                            {
                                                "id": "PVTSSF_status",
                                                "name": "Status",
                                                "options": [
                                                    {
                                                        "id": "option-ready",
                                                        "name": "Ready",
                                                    },
                                                    {
                                                        "id": "option-in-progress",
                                                        "name": "In Progress",
                                                    },
                                                    {
                                                        "id": "option-done",
                                                        "name": "Done",
                                                    },
                                                ],
                                            }
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                                "content": {
                                    "number": 42,
                                    "state": "OPEN",
                                    "title": "Example task",
                                    "body": "Details",
                                    "repository": {"nameWithOwner": "org/repo"},
                                },
                                "fieldValues": {
                                    "nodes": [
                                        {
                                            **project_status,
                                            "field": {
                                                "id": "PVTSSF_status",
                                                "name": "Status",
                                            },
                                        }
                                    ],
                                    "pageInfo": {"hasNextPage": False},
                                },
                            }
                        }
                    },
                )
            option_id = body["variables"]["optionId"]
            project_updates.append(option_id)
            project_status.update(
                {
                    "option-in-progress": {
                        "name": "In Progress",
                        "optionId": "option-in-progress",
                    },
                    "option-done": {"name": "Done", "optionId": "option-done"},
                }.get(option_id, project_status)
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "updateProjectV2ItemFieldValue": {
                            "projectV2Item": {"id": "PVTI_item"}
                        },
                    }
                },
            )

        if request.url.path == "/repos/org/repo":
            return httpx.Response(200, json={"full_name": "org/repo"})
        if request.url.path.endswith("/pulls/17"):
            return httpx.Response(
                200,
                json={"id": 9001, "head": {"sha": "abc123"}},
            )
        if request.url.path.endswith("/check-runs"):
            page = request.url.params.get("page", "1")
            check_runs = {
                "1": [
                    {
                        "name": "tests",
                        "status": "completed",
                        "conclusion": "failure",
                        "completed_at": "2025-01-01T00:00:00Z",
                        "app": {"id": 1},
                    },
                    {
                        "name": "tests",
                        "status": "completed",
                        "conclusion": "success",
                        "completed_at": "2025-01-02T00:00:00Z",
                        "app": {"id": 1},
                    },
                    {
                        "name": "lint",
                        "status": "in_progress",
                        "conclusion": None,
                        "completed_at": None,
                        "started_at": "2025-01-03T00:00:00Z",
                        "created_at": "2025-01-03T00:00:00Z",
                        "app": {"id": 2},
                    },
                ],
                "2": [
                    {
                        "name": "docs",
                        "status": "completed",
                        "conclusion": "success",
                        "completed_at": "2025-01-04T00:00:00Z",
                        "app": {"id": 3},
                    }
                ],
            }.get(page, [])
            headers = {}
            if page in {"1", "2"}:
                next_page = str(int(page) + 1)
                headers["Link"] = (
                    f'<{request.url.copy_set_param("page", next_page)}>; rel="next"'
                )
            return httpx.Response(200, json={"check_runs": check_runs}, headers=headers)
        page = request.url.params.get("page", "1")
        statuses = {
            "1": [
                {
                    "context": "legacy",
                    "state": "failure",
                    "updated_at": "2025-01-01T00:00:00Z",
                },
                {
                    "context": "legacy",
                    "state": "success",
                    "updated_at": "2025-01-02T00:00:00Z",
                },
            ],
            "2": [
                {
                    "context": "deploy",
                    "state": "success",
                    "updated_at": "2025-01-03T00:00:00Z",
                }
            ],
        }.get(page, [])
        headers = {}
        if page in {"1", "2"}:
            next_page = str(int(page) + 1)
            headers["Link"] = (
                f'<{request.url.copy_set_param("page", next_page)}>; rel="next"'
            )
        return httpx.Response(200, json=statuses, headers=headers)

    client, public_key = _client(tmp_path, httpx.MockTransport(handle))
    try:
        item = client.get_project_item("PVTI_item", 654)
        assert item["project_node_id"] == "PVT_project"
        assert item["project_owner"] == "example-org"
        assert item["project_owner_type"] == "organization"
        assert item["status_option_id"] == "option-ready"
        assert item["status_option_name"] == "Ready"
        assert item["in_progress_option_id"] == "option-in-progress"
        assert item["is_archived"] is False
        assert item["done_option_name"] == "Done"
        assert item["issue"]["state"] == "OPEN"
        assert item["issue"]["repository"] == "org/repo"

        ci = client.get_pull_request_ci("org/repo", 17, 654)
        assert ci["pull_request_id"] == "9001"
        assert ci["ci_checks"] == [
            {"name": "tests", "status": "success"},
            {"name": "lint", "status": "pending"},
            {"name": "docs", "status": "success"},
            {"name": "legacy", "status": "success"},
            {"name": "deploy", "status": "success"},
        ]
        assert ci["ci_complete"] is False
        assert [
            request.url.params.get("page", "1")
            for request in requests
            if request.url.path.endswith(("/check-runs", "/statuses"))
        ] == ["1", "2", "3", "1", "2", "3"]

        task_state = {
            "project_node_id": "PVT_project",
            "project_item_id": "PVTI_item",
            "project_owner": "example-org",
            "project_owner_type": "organization",
            "target_repository": "org/repo",
        }
        started = client.mark_task_in_progress(task_state, 654)
        assert "updateProjectV2ItemFieldValue" in started
        assert client.mark_task_in_progress(task_state, 654) == {
            "updated": False,
            "status": "In Progress",
        }
        update = client.mark_task_done(task_state, 654)
        assert "updateProjectV2ItemFieldValue" in update
        assert project_updates == ["option-in-progress", "option-done"]
        assert (
            len(
                [
                    request
                    for request in requests
                    if "/access_tokens" in request.url.path
                ]
            )
            == 1
        )
    finally:
        client.close()


def test_pagination_cannot_redirect_installation_token_to_another_host(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        assert request.headers["Authorization"] == "token installation-token"
        if request.url.path.endswith("/pulls/17"):
            return httpx.Response(
                200,
                json={"id": 9001, "head": {"sha": "abc123"}},
            )
        return httpx.Response(
            200,
            json={"check_runs": []},
            headers={"Link": '<https://attacker.example/collect?page=2>; rel="next"'},
        )

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        with pytest.raises(ValueError) as error:
            client.get_pull_request_ci("org/repo", 17, 654)
        assert "changed API host" in str(error.value)
        assert not any(
            request.url.path.endswith("/check-runs")
            and request.url.params.get("page") == "2"
            for request in requests
        )
    finally:
        client.close()


def test_completion_revalidates_merged_pr_identity_and_current_checks(tmp_path):
    client, _ = _client(tmp_path, httpx.MockTransport(lambda _: httpx.Response(200)))
    try:
        pull_request = {
            "id": 9001,
            "state": "closed",
            "merged": True,
            "merged_by": {"login": "human-reviewer", "type": "User"},
            "base": {"ref": "main"},
        }
        required_rules = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "required"}]},
            }
        ]

        class FakeResponse:
            def __init__(self, value):
                self.value = value

            def json(self):
                return self.value

        client._sdk_client = lambda *_args, **_kwargs: SimpleNamespace(
            rest=SimpleNamespace(
                pulls=SimpleNamespace(
                    get=lambda *_args: SimpleNamespace(json=lambda: pull_request)
                ),
                repos=SimpleNamespace(
                    get_branch_rules=lambda *_args: FakeResponse(required_rules),
                    get_branch_protection=lambda *_args: FakeResponse(
                        {"required_status_checks": None}
                    ),
                ),
            )
        )
        client.get_pull_request_ci = lambda *_args: {
            "pull_request_id": "9001",
            "ci_checks": [{"name": "required", "status": "success"}],
            "ci_complete": True,
        }
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": True
        }
        pull_request["merged_by"] = {"login": "automation[bot]", "type": "Bot"}
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }
        pull_request["merged_by"] = None
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }
        pull_request["merged_by"] = {"login": "human-reviewer", "type": "User"}
        required_rules[0]["parameters"]["required_status_checks"] = [
            {"context": "new-required-context"}
        ]
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }
        required_rules[0]["parameters"]["required_status_checks"] = [
            {"context": "required"}
        ]
        assert client.verify_pull_request_completion("org/repo", 17, "wrong", 654) == {
            "verified": False
        }

        client.get_pull_request_ci = lambda *_args: {
            "pull_request_id": "9001",
            "ci_checks": [{"name": "required", "status": "pending"}],
            "ci_complete": False,
        }
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }

        client.get_pull_request_ci = lambda *_args: {
            "pull_request_id": "9001",
            "ci_checks": [],
            "ci_complete": True,
        }
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }
        assert client.verify_pull_request_completion("org/repo", 17, "9001", 654) == {
            "verified": False
        }
    finally:
        client.close()


def test_empty_fully_paginated_ci_snapshot_is_complete_but_unavailable(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        if request.url.path.endswith("/pulls/17"):
            return httpx.Response(
                200,
                json={"id": 9001, "head": {"sha": "abc123"}},
            )
        if request.url.path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": []})
        return httpx.Response(200, json=[])

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        ci = client.get_pull_request_ci("org/repo", 17, 654)
    finally:
        client.close()

    assert ci == {
        "pull_request_id": "9001",
        "head_sha": "abc123",
        "ci_checks": [],
        "ci_complete": True,
    }
    assert any(request.url.path.endswith("/check-runs") for request in requests)
    assert any(request.url.path.endswith("/statuses") for request in requests)


def test_repository_ci_readiness_requires_applicable_workflow_and_required_checks(
    tmp_path,
    monkeypatch,
):
    workflow_content = b64encode(
        b"name: Tests\non:\n  pull_request:\n    branches: [main]\n"
    ).decode("ascii")
    rules = [
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [{"context": "tests", "integration_id": 1}]
            },
        }
    ]

    class FakeResponse:
        def __init__(self, value):
            self.value = value

        def json(self):
            return self.value

    class FakeRest:
        def __init__(self):
            classic_protection = {"required_status_checks": None}
            self.repos = SimpleNamespace(
                get=lambda *_args: FakeResponse({"default_branch": "main"}),
                get_content=lambda *_args, **_kwargs: FakeResponse(
                    {"content": workflow_content}
                ),
                get_branch_rules=lambda *_args: FakeResponse(rules),
                get_branch_protection=lambda *_args: FakeResponse(classic_protection),
            )
            self.classic_protection = classic_protection
            self.actions = SimpleNamespace(
                list_repo_workflows=lambda **_kwargs: None,
            )

        def paginate(self, *_args, **_kwargs):
            return [{"state": "active", "path": ".github/workflows/tests.yml"}]

    rest = FakeRest()
    client, _ = _client(tmp_path, httpx.MockTransport(lambda _request: None))
    monkeypatch.setattr(
        client,
        "_rest_client",
        lambda *_args, **_kwargs: nullcontext(SimpleNamespace(rest=rest)),
    )
    try:
        assert client.get_repository_ci_readiness("org/repo", 654) == {
            "status": "READY",
            "default_branch": "main",
        }

        rules.clear()
        not_configured = client.get_repository_ci_readiness("org/repo", 654)
        assert not_configured["status"] == "NOT_CONFIGURED"
        assert "required status checks" in not_configured["error"]

        rest.classic_protection["required_status_checks"] = {
            "contexts": ["legacy-tests"],
            "checks": [],
        }
        assert client.get_repository_ci_readiness("org/repo", 654) == {
            "status": "READY",
            "default_branch": "main",
        }
    finally:
        client.close()


def test_repository_ci_readiness_reports_missing_permission_as_unknown(
    tmp_path,
    monkeypatch,
):
    class FakeResponse:
        def json(self):
            return {"default_branch": "main"}

    class FakeRest:
        def __init__(self):
            self.repos = SimpleNamespace(get=lambda *_args: FakeResponse())
            self.actions = SimpleNamespace(list_repo_workflows=lambda **_kwargs: None)

        def paginate(self, *_args, **_kwargs):
            return []

    def deny_rules(*_args):
        request = httpx.Request("GET", "https://api.github.com/repos/org/repo/rules")
        httpx.Response(403, request=request).raise_for_status()

    rest = FakeRest()
    rest.repos.get_branch_rules = lambda *_args: SimpleNamespace(json=lambda: [])
    rest.repos.get_branch_protection = deny_rules
    client, _ = _client(tmp_path, httpx.MockTransport(lambda _request: None))
    monkeypatch.setattr(
        client,
        "_rest_client",
        lambda *_args, **_kwargs: nullcontext(SimpleNamespace(rest=rest)),
    )
    try:
        readiness = client.get_repository_ci_readiness("org/repo", 654)
    finally:
        client.close()

    assert readiness["status"] == "UNKNOWN"
    assert "Administration: read" in readiness["error"]
    assert "404 may also mean" in readiness["error"]


@pytest.mark.parametrize(
    ("triggers", "expected"),
    [
        ("pull_request", True),
        (["push", "pull_request"], True),
        ({"pull_request": {"branches": ["main"]}}, True),
        ({"pull_request": {"branches": ["release/**"]}}, None),
        ({"pull_request": {"branches": ["release"]}}, False),
        ({"pull_request": {"paths": ["src/**"]}}, None),
        ("push", False),
    ],
)
def test_workflow_default_base_applicability_is_conservative(triggers, expected):
    assert _workflow_applies_to_default_pr_base({"on": triggers}, "main") is expected


def test_project_node_id_is_derived_from_resolved_webhook_item():
    class FakeAPI:
        def get_project_item(self, item_node_id, installation_id):
            assert item_node_id == "PVTI_item"
            assert installation_id == 654
            return {
                "project_node_id": "PVT_from_webhook",
                "project_owner": "example-org",
                "project_owner_type": "organization",
                "status_field_name": "Status",
                "status_option_name": "Ready",
                "issue": {"repository": "org/repo"},
            }

    class FakeStore:
        def task_context(self, _task_id):
            return None

    normalizer = GitHubEventNormalizer(FakeAPI(), ProjectEventConfig())
    event = normalizer(
        GitHubWebhook(
            event_name="projects_v2_item",
            delivery_id="delivery-1",
            installation_id=654,
            payload={
                "action": "edited",
                "projects_v2_item": {"node_id": "PVTI_item"},
            },
        ),
        store=FakeStore(),
    )

    assert event["project_node_id"] == "PVT_from_webhook"
    assert event["project_owner"] == "example-org"
    assert event["project_owner_type"] == "organization"
    assert event["installation_id"] == 654
    ready_schema = json.loads(
        (
            Path(__file__).resolve().parents[2] / "contracts/events/v1/ready.json"
        ).read_text()
    )
    Draft202012Validator(ready_schema).validate(
        {**event, "webhook_delivery_id": "delivery-1"}
    )


def test_ci_event_is_validated_against_contract_before_enqueue():
    class FakeAPI:
        def get_pull_request_ci(self, repository, pull_request_number, installation_id):
            assert repository == "org/repo"
            assert pull_request_number == 17
            assert installation_id == 654
            return {
                "pull_request_id": "9001",
                "head_sha": "abc123",
                "ci_checks": [{"name": "required", "status": "success"}],
                "ci_complete": True,
            }

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="check_run",
            delivery_id="ci-delivery-1",
            installation_id=654,
            payload={
                "action": "completed",
                "repository": {"full_name": "org/repo"},
                "check_run": {"pull_requests": [{"number": 17}]},
            },
        ),
        FakeAPI(),
    )

    assert event["event_type"] == "ci"
    assert event["ci_complete"] is True


def test_merged_event_is_validated_against_contract_before_enqueue():
    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request",
            delivery_id="merged-delivery-1",
            installation_id=654,
            payload={
                "action": "closed",
                "repository": {"full_name": "org/repo"},
                "number": 17,
                "pull_request": {"id": 9001, "merged": True},
            },
        ),
        object(),
    )

    assert event["event_type"] == "merged"
    assert event["merged"] is True


def test_changes_requested_review_queues_bounded_inline_feedback():
    class FakeAPI:
        def get_pull_request(self, repository, pull_request_number, installation_id):
            assert (repository, pull_request_number, installation_id) == (
                "org/repo",
                17,
                654,
            )
            return {"pull_request_id": "9001", "head_sha": "review-head"}

        def get_pull_request_review_comments(
            self, repository, pull_request_number, review_id, installation_id
        ):
            assert (repository, pull_request_number, review_id, installation_id) == (
                "org/repo",
                17,
                1234,
                654,
            )
            return [
                {
                    "id": 4461111142,
                    "path": "README.md",
                    "line": 4,
                    "diff_hunk": "@@ -1 +1 @@\n-old\n+new",
                    "body": "Please revert this unrelated change.",
                }
            ]

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review",
            delivery_id="review-delivery-1",
            installation_id=654,
            payload={
                "action": "submitted",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "review": {
                    "id": 1234,
                    "state": "changes_requested",
                    "body": "",
                },
            },
        ),
        FakeAPI(),
    )

    assert event["event_type"] == "review_changes_requested"
    assert event["event_pull_request_id"] == "9001"
    assert event["event_head_sha"] == "review-head"
    assert event["review_feedback"] == (
        "Inline comment [review comment ID: 4461111142] on README.md:4:\n"
        "Please revert this unrelated change."
    )
    assert event["review_comment_ids"] == ["4461111142"]
    assert event["inline_review_contexts"]["4461111142"] == {
        "path": "README.md",
        "line": 4,
        "diff_hunk": "@@ -1 +1 @@\n-old\n+new",
    }


def test_changes_requested_review_without_feedback_queues_fallback():
    class FakeAPI:
        def get_pull_request(self, *_args):
            return {"pull_request_id": "9001", "head_sha": "review-head"}

        def get_pull_request_review_comments(self, *_args):
            return []

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review",
            delivery_id="review-delivery-empty-feedback",
            installation_id=654,
            payload={
                "action": "submitted",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "review": {
                    "id": 1234,
                    "state": "changes_requested",
                    "body": "  ",
                },
            },
        ),
        FakeAPI(),
    )

    assert event["event_type"] == "review_changes_requested"
    assert event["review_feedback"] == (
        "Reviewer requested changes but provided no details."
    )


@pytest.mark.parametrize(
    "pull_request",
    [
        {"pull_request_id": "9001", "head_sha": ""},
        {"pull_request_id": "different-pr", "head_sha": "review-head"},
    ],
)
def test_changes_requested_review_requires_matching_current_pr_head(pull_request):
    class FakeAPI:
        def get_pull_request_review_comments(self, *_args):
            return []

        def get_pull_request(self, *_args):
            return pull_request

    with pytest.raises(TypeError, match="matching pull request head"):
        _normalize_and_validate_queued_event(
            GitHubWebhook(
                event_name="pull_request_review",
                delivery_id="review-delivery-invalid-head",
                installation_id=654,
                payload={
                    "action": "submitted",
                    "repository": {"full_name": "org/repo"},
                    "pull_request": {"id": 9001, "number": 17},
                    "review": {
                        "id": 1234,
                        "state": "changes_requested",
                        "body": "Please make this correction.",
                    },
                },
            ),
            FakeAPI(),
        )


def test_changes_requested_review_without_nested_pull_request_number_is_ignored():
    event = GitHubEventNormalizer(object(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="pull_request_review",
            delivery_id="review-delivery-missing-number",
            installation_id=654,
            payload={
                "action": "submitted",
                "repository": {"full_name": "org/repo"},
                "number": 17,
                "pull_request": {"id": 9001},
                "review": {
                    "id": 1234,
                    "state": "changes_requested",
                    "body": "Please address this review.",
                },
            },
        ),
        store=object(),
    )

    assert event is None


def test_human_pr_comment_is_queued_as_feedback_reply():
    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="issue_comment",
            delivery_id="comment-delivery-1",
            installation_id=654,
            payload={
                "action": "created",
                "repository": {"full_name": "org/repo"},
                "issue": {
                    "id": 9001,
                    "number": 17,
                    "pull_request": {"url": "https://api.github.com/pulls/17"},
                },
                "comment": {
                    "id": 4461111143,
                    "body": "Yes, include archived records.",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        object(),
    )

    assert event["event_type"] == "human_feedback_reply"
    assert event["event_pull_request_id"] == "9001"
    assert event["human_feedback_reply"] == "Yes, include archived records."


def test_edited_root_review_comment_with_agent_command_queues_repair_direction():
    class FakeAPI:
        def get_pull_request(self, repository, pull_request_number, installation_id):
            assert (repository, pull_request_number, installation_id) == (
                "org/repo",
                17,
                654,
            )
            return {"pull_request_id": "9001", "head_sha": "current-head"}

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="agent-repair-delivery",
            installation_id=654,
            payload={
                "action": "edited",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4461111142,
                    "body": "/agent Those changes wasn't requested. Revert.",
                    "path": "README.md",
                    "line": 34,
                    "start_line": 28,
                    "side": "RIGHT",
                    "diff_hunk": "@@ -28,7 +28,7 @@\n-├── source/\n+−── source/",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        FakeAPI(),
    )

    assert event["event_type"] == "agent_repair_requested"
    assert event["event_pull_request_id"] == "9001"
    assert event["event_head_sha"] == "current-head"
    assert event["repair_direction"] == "Those changes wasn't requested. Revert."
    assert event["review_comment_ids"] == ["4461111142"]
    assert event["inline_review_context"] == {
        "path": "README.md",
        "line": 34,
        "start_line": 28,
        "side": "RIGHT",
        "diff_hunk": "@@ -28,7 +28,7 @@\n-├── source/\n+−── source/",
    }
    assert "human_feedback_reply" not in event


def test_created_agent_reply_queues_repair_on_inline_thread_root():
    class FakeAPI:
        def get_pull_request(self, repository, pull_request_number, installation_id):
            assert (repository, pull_request_number, installation_id) == (
                "org/repo",
                17,
                654,
            )
            return {"pull_request_id": "9001", "head_sha": "current-head"}

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="agent-reply-delivery",
            installation_id=654,
            payload={
                "action": "created",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4462864676,
                    "in_reply_to_id": 4461111142,
                    "body": "/agent Restore the README tree block to the PR base version. Keep all entries; only restore the original tree connector characters.",
                    "path": "README.md",
                    "line": 34,
                    "start_line": 28,
                    "side": "RIGHT",
                    "diff_hunk": "@@ -28,7 +28,7 @@\n-├── source/\n+−── source/",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        FakeAPI(),
    )

    assert event["event_type"] == "agent_repair_requested"
    assert event["event_pull_request_id"] == "9001"
    assert event["event_head_sha"] == "current-head"
    assert event["repair_direction"] == (
        "Restore the README tree block to the PR base version. Keep all entries; "
        "only restore the original tree connector characters."
    )
    assert event["review_comment_ids"] == ["4461111142"]
    assert event["command_comment_id"] == "4462864676"
    assert event["inline_review_context"] == {
        "path": "README.md",
        "line": 34,
        "start_line": 28,
        "side": "RIGHT",
        "diff_hunk": "@@ -28,7 +28,7 @@\n-├── source/\n+−── source/",
    }
    assert "human_feedback_reply" not in event


def test_agent_repair_fetches_inline_hunk_when_webhook_omits_it():
    class FakeAPI:
        def get_pull_request(self, *_args):
            return {"pull_request_id": "9001", "head_sha": "current-head"}

        def get_pull_request_review_comments(self, *args):
            assert args == ("org/repo", 17, 1234, 654)
            return [
                {
                    "id": 4461111142,
                    "path": "README.md",
                    "line": 34,
                    "start_line": 28,
                    "side": "RIGHT",
                    "diff_hunk": "@@ -28,7 +28,7 @@\n-├── source/\n+−── source/",
                }
            ]

    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="agent-repair-hunk-fallback",
            installation_id=654,
            payload={
                "action": "edited",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4461111142,
                    "pull_request_review_id": 1234,
                    "body": "/agent Those changes wasn't requested. Revert.",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        FakeAPI(),
    )

    assert event["inline_review_context"]["path"] == "README.md"
    assert event["inline_review_context"]["line"] == 34
    assert event["inline_review_context"]["diff_hunk"].startswith("@@ -28")


@pytest.mark.parametrize(
    ("action", "body", "reply_to_id", "sender"),
    [
        ("edited", "Please revert this.", None, {"type": "User"}),
        ("edited", "/agent", None, {"type": "User"}),
        ("edited", "/agentx Please revert this.", None, {"type": "User"}),
        ("edited", "/agent Please revert this.", 4461111141, {"type": "User"}),
        ("edited", "/agent Please revert this.", None, {"type": "Bot"}),
        ("created", "/agent Please revert this.", None, {"type": "User"}),
    ],
)
def test_review_comment_edit_requires_root_human_agent_command(
    action, body, reply_to_id, sender
):
    comment = {"body": body}
    if reply_to_id is not None:
        comment["in_reply_to_id"] = reply_to_id
    event = GitHubEventNormalizer(object(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="ignored-agent-command",
            installation_id=654,
            payload={
                "action": action,
                "comment": comment,
                "sender": sender,
            },
        ),
        object(),
    )

    assert event is None


def test_agent_repair_request_requires_matching_current_pull_request_head():
    class FakeAPI:
        def get_pull_request(self, *_args):
            return {"pull_request_id": "different-pr", "head_sha": "current-head"}

    with pytest.raises(TypeError, match="matching pull request head"):
        _normalize_and_validate_queued_event(
            GitHubWebhook(
                event_name="pull_request_review_comment",
                delivery_id="agent-repair-wrong-pr",
                installation_id=654,
                payload={
                    "action": "edited",
                    "repository": {"full_name": "org/repo"},
                    "pull_request": {"id": 9001, "number": 17},
                    "comment": {
                        "id": 4461111142,
                        "body": "/agent Revert the change.",
                    },
                    "sender": {"login": "human-reviewer", "type": "User"},
                },
            ),
            FakeAPI(),
        )


def test_human_review_comment_reply_is_queued_with_parent_comment_id():
    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="review-comment-reply-delivery",
            installation_id=654,
            payload={
                "action": "created",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4461111143,
                    "in_reply_to_id": 4461111142,
                    "body": "Yes, revert that README change.",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        object(),
    )

    assert event["event_type"] == "human_feedback_reply"
    assert event["human_feedback_reply"] == "Yes, revert that README change."
    assert event["reply_to_comment_id"] == "4461111142"
    assert event["reply_comment_id"] == "4461111143"
    assert event["reply_action"] == "created"


def test_edited_human_review_comment_reply_is_queued_as_answer_revision():
    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="edited-review-comment-reply-delivery",
            installation_id=654,
            payload={
                "action": "edited",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4461111143,
                    "in_reply_to_id": 4461111142,
                    "body": "Yes, revert the README change completely.",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        object(),
    )

    assert event["event_type"] == "human_feedback_reply"
    assert event["human_feedback_reply"] == "Yes, revert the README change completely."
    assert event["reply_to_comment_id"] == "4461111142"
    assert event["reply_comment_id"] == "4461111143"
    assert event["reply_action"] == "edited"


def test_edited_agent_review_comment_reply_is_not_an_explicit_repair_command():
    event = _normalize_and_validate_queued_event(
        GitHubWebhook(
            event_name="pull_request_review_comment",
            delivery_id="edited-agent-review-comment-reply-delivery",
            installation_id=654,
            payload={
                "action": "edited",
                "repository": {"full_name": "org/repo"},
                "pull_request": {"id": 9001, "number": 17},
                "comment": {
                    "id": 4462864676,
                    "in_reply_to_id": 4461111142,
                    "body": "/agent Restore the README tree block.",
                },
                "sender": {"login": "human-reviewer", "type": "User"},
            },
        ),
        object(),
    )

    assert event["event_type"] == "human_feedback_reply"
    assert event["reply_action"] == "edited"
    assert event["reply_to_comment_id"] == "4461111142"


def test_bot_pr_comment_is_not_queued_as_feedback_reply():
    event = GitHubEventNormalizer(object(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="issue_comment",
            delivery_id="comment-delivery-bot",
            installation_id=654,
            payload={
                "action": "created",
                "repository": {"full_name": "org/repo"},
                "issue": {
                    "id": 9001,
                    "number": 17,
                    "pull_request": {"url": "https://api.github.com/pulls/17"},
                },
                "comment": {"body": "Agent question"},
                "sender": {"login": "codefactory[bot]", "type": "Bot"},
            },
        ),
        object(),
    )

    assert event is None


def test_pending_review_does_not_fetch_comments_or_queue_repair():
    class FakeAPI:
        def get_pull_request_review_comments(self, *_args):
            raise AssertionError("draft reviews must not trigger repair")

    event = GitHubEventNormalizer(FakeAPI(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="pull_request_review",
            delivery_id="review-delivery-pending",
            installation_id=654,
            payload={
                "action": "edited",
                "repository": {"full_name": "org/repo"},
                "number": 17,
                "pull_request": {"id": 9001},
                "review": {"id": 1234, "state": "pending", "body": ""},
            },
        ),
        object(),
    )

    assert event is None


def test_review_comment_api_returns_comments_for_the_submitted_review(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        assert request.method == "GET"
        assert request.url.path == ("/repos/org/repo/pulls/17/reviews/1234/comments")
        return httpx.Response(
            200,
            json=[{"path": "README.md", "line": 4, "body": "Revert this."}],
        )

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        comments = client.get_pull_request_review_comments("org/repo", 17, 1234, 654)
    finally:
        client.close()

    assert comments == [{"path": "README.md", "line": 4, "body": "Revert this."}]
    assert len(requests) == 2


def test_issue_comment_api_finds_dedupe_marker_and_creates_comment(tmp_path):
    requests = []
    marker = "<!-- codefactory-human-feedback:abc -->"

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        if request.method == "GET":
            assert request.url.path == "/repos/org/repo/issues/17/comments"
            return httpx.Response(
                200,
                json=[{"id": 71, "body": f"Question?\n\n{marker}"}],
            )
        assert request.method == "POST"
        assert request.url.path == "/repos/org/repo/issues/17/comments"
        assert json.loads(request.content) == {"body": f"Question?\n\n{marker}"}
        return httpx.Response(201, json={"id": 72, "body": "Question"})

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        existing = client.find_issue_comment("org/repo", 17, marker, 654)
        created = client.create_issue_comment(
            "org/repo", 17, f"Question?\n\n{marker}", 654
        )
    finally:
        client.close()

    assert existing == "71"
    assert created["id"] == 72
    assert len(requests) == 3


def test_review_comment_api_finds_marker_and_replies_to_source_comment(tmp_path):
    requests = []
    marker = "<!-- codefactory-human-feedback:abc -->"

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        if request.method == "GET":
            assert request.url.path == "/repos/org/repo/pulls/17/comments"
            return httpx.Response(
                200,
                json=[{"id": 71, "body": f"Question?\n\n{marker}"}],
            )
        assert request.method == "POST"
        assert request.url.path == "/repos/org/repo/pulls/17/comments/55/replies"
        assert json.loads(request.content) == {"body": f"Question?\n\n{marker}"}
        return httpx.Response(201, json={"id": 72, "body": "Question"})

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        existing = client.find_review_comment("org/repo", 17, marker, 654)
        created = client.create_review_comment_reply(
            "org/repo", 17, 55, f"Question?\n\n{marker}", 654
        )
    finally:
        client.close()

    assert existing == "71"
    assert created["id"] == 72
    assert len(requests) == 3


def test_project_event_cannot_switch_an_existing_tasks_installation():
    class FakeAPI:
        def get_project_item(self, *_args):
            raise AssertionError("mismatched installation must not access GitHub")

    class FakeStore:
        def task_context(self, _task_id):
            return {
                "project_owner": "example-org",
                "project_owner_type": "organization",
                "project_node_id": "PVT_any_project",
                "project_item_id": "PVTI_item",
                "target_repository": "org/repo",
                "installation_id": "654",
            }

    normalizer = GitHubEventNormalizer(FakeAPI(), ProjectEventConfig())
    event = normalizer(
        GitHubWebhook(
            event_name="projects_v2_item",
            delivery_id="delivery-2",
            installation_id=987,
            payload={
                "action": "edited",
                "projects_v2_item": {"node_id": "PVTI_item"},
            },
        ),
        store=FakeStore(),
    )

    assert event is None


def test_project_event_ignores_non_ready_status():
    class FakeAPI:
        def get_project_item(self, *_args):
            return {
                "project_node_id": "PVT_any_project",
                "project_owner": "example-org",
                "project_owner_type": "organization",
                "status_field_name": "Status",
                "status_option_name": "In Progress",
                "issue": {"repository": "org/repo"},
            }

    class FakeStore:
        def task_context(self, _task_id):
            return None

    event = GitHubEventNormalizer(FakeAPI(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="projects_v2_item",
            delivery_id="delivery-not-ready",
            installation_id=654,
            payload={
                "action": "edited",
                "projects_v2_item": {"node_id": "PVTI_item"},
            },
        ),
        store=FakeStore(),
    )
    assert event is None


def test_repeated_ready_edit_does_not_resolve_or_enqueue_again():
    class FakeAPI:
        def get_project_item(self, *_args):
            raise AssertionError("known Ready task must not be resolved again")

    class FakeStore:
        def task_context(self, _task_id):
            return {
                "project_owner": "example-org",
                "project_owner_type": "organization",
                "project_node_id": "PVT_any_project",
                "project_item_id": "PVTI_item",
                "target_repository": "org/repo",
                "installation_id": "654",
            }

    event = GitHubEventNormalizer(FakeAPI(), ProjectEventConfig())(
        GitHubWebhook(
            event_name="projects_v2_item",
            delivery_id="delivery-repeat",
            installation_id=654,
            payload={
                "action": "edited",
                "projects_v2_item": {"node_id": "PVTI_item"},
            },
        ),
        store=FakeStore(),
    )
    assert event is None


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ([], "status field is missing or ambiguous"),
        (
            [
                {"id": "field-1", "name": "Status", "options": []},
                {"id": "field-2", "name": "Status", "options": []},
            ],
            "status field is missing or ambiguous",
        ),
        (
            [
                {
                    "id": "field-1",
                    "name": "Status",
                    "options": [{"id": "done", "name": "Done"}],
                }
            ],
            "option 'Ready' is missing or ambiguous",
        ),
        (
            [
                {
                    "id": "field-1",
                    "name": "Status",
                    "options": [{"id": "ready", "name": "Ready"}],
                }
            ],
            "option 'Done' is missing or ambiguous",
        ),
        (
            [
                {
                    "id": "field-1",
                    "name": "Status",
                    "options": [
                        {"id": "ready", "name": "Ready"},
                        {"id": "done-1", "name": "Done"},
                        {"id": "done-2", "name": "Done"},
                    ],
                }
            ],
            "option 'Done' is missing or ambiguous",
        ),
        (
            [
                {
                    "id": "field-1",
                    "name": "Status",
                    "options": [
                        {"id": "ready-1", "name": "Ready"},
                        {"id": "ready-2", "name": "Ready"},
                        {"id": "done", "name": "Done"},
                    ],
                }
            ],
            "option 'Ready' is missing or ambiguous",
        ),
    ],
)
def test_project_item_rejects_missing_or_ambiguous_status_configuration(
    tmp_path,
    fields,
    message,
):
    client, _ = _client(
        tmp_path,
        httpx.MockTransport(lambda _: httpx.Response(200)),
    )
    try:
        with pytest.raises(RuntimeError, match=message):
            client._project_status_configuration(
                {"fields": {"nodes": fields, "pageInfo": {"hasNextPage": False}}}
            )
    finally:
        client.close()


def test_project_status_configuration_fails_closed_when_fields_are_truncated(
    tmp_path,
):
    client, _ = _client(
        tmp_path,
        httpx.MockTransport(lambda _: httpx.Response(200)),
    )
    try:
        with pytest.raises(RuntimeError, match="fields are incomplete"):
            client._project_status_configuration(
                {"fields": {"nodes": [], "pageInfo": {"hasNextPage": True}}}
            )
    finally:
        client.close()


def test_installation_tokens_are_cached_independently(tmp_path):
    token_requests = []
    token_counts = {}

    def handle(request):
        if request.url.path.endswith("/access_tokens"):
            installation_id = int(request.url.path.split("/")[3])
            token_counts[installation_id] = token_counts.get(installation_id, 0) + 1
            count = token_counts[installation_id]
            token_requests.append(installation_id)
            expires_at = (
                "2000-01-01T00:00:00Z"
                if installation_id == 654 and count == 1
                else "2099-01-01T00:00:00Z"
            )
            return httpx.Response(
                201,
                json={
                    "token": f"token-{installation_id}-{count}",
                    "expires_at": expires_at,
                },
            )
        return httpx.Response(200, json={"ok": True})

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        for installation_id in (654, 987, 654, 654):
            client.get_repository("example/project", installation_id)
        assert token_requests == [654, 987, 654]
    finally:
        client.close()


def test_request_timeout_is_applied_to_token_and_rest_requests(tmp_path):
    timeouts = []

    def handle(request):
        timeouts.append(request.extensions["timeout"])
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        return httpx.Response(200, json={"full_name": "example/project"})

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        client.get_repository("example/project", 654, timeout=1.25)
    finally:
        client.close()

    assert len(timeouts) == 2
    assert all(timeout["connect"] == 1.25 for timeout in timeouts)
    assert all(timeout["read"] == 1.25 for timeout in timeouts)


def test_http_errors_preserve_404_handling_and_disable_retries(tmp_path):
    attempts = {}

    def handle(request):
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        attempts[request.url.path] = attempts.get(request.url.path, 0) + 1
        if request.url.path.endswith("/git/ref/heads/missing"):
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500, json={"message": "Internal Server Error"})

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        assert client.get_ref("example/project", "missing", 654) is None
        with pytest.raises(httpx.HTTPStatusError) as error:
            client.get_repository("example/project", 654)
        assert error.value.response.status_code == 500
    finally:
        client.close()

    assert attempts == {
        "/repos/example/project/git/ref/heads/missing": 1,
        "/repos/example/project": 1,
    }


@pytest.mark.parametrize(
    ("owner_type", "owner_login"),
    [("Organization", "example-org"), ("User", "example-user")],
)
def test_project_item_resolves_supported_owner_types(tmp_path, owner_type, owner_login):
    def handle(request):
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        if request.url.path.startswith("/repos/"):
            return httpx.Response(200, json={"full_name": "example/project"})
        return httpx.Response(
            200,
            json={
                "data": {
                    "node": {
                        "id": "PVTI_item",
                        "content": {
                            "number": 42,
                            "state": "OPEN",
                            "title": "Task",
                            "body": "Details",
                            "repository": {"nameWithOwner": "example/project"},
                        },
                        "fieldValues": {
                            "nodes": [
                                {
                                    "name": "Ready",
                                    "optionId": "ready",
                                    "field": {
                                        "id": "status-field",
                                        "name": "Status",
                                    },
                                }
                            ],
                            "pageInfo": {"hasNextPage": False},
                        },
                        "project": {
                            "id": "PVT_project",
                            "owner": {
                                "__typename": owner_type,
                                "login": owner_login,
                            },
                            "fields": {
                                "nodes": [
                                    {
                                        "id": "status-field",
                                        "name": "Status",
                                        "options": [
                                            {"id": "ready", "name": "Ready"},
                                            {"id": "done", "name": "Done"},
                                        ],
                                    }
                                ],
                                "pageInfo": {"hasNextPage": False},
                            },
                        },
                    }
                }
            },
        )

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        item = client.get_project_item("PVTI_item", 654)
        assert item["project_owner"] == owner_login
        assert item["project_owner_type"] == owner_type.lower()
    finally:
        client.close()


def test_project_item_rejects_repository_unavailable_to_event_installation(tmp_path):
    client, _ = _client(
        tmp_path,
        httpx.MockTransport(lambda _: httpx.Response(200)),
    )
    client._graphql = lambda *_args, **_kwargs: {
        "node": {
            "id": "PVTI_item",
            "isArchived": False,
            "project": {
                "id": "PVT_project",
                "owner": {"__typename": "User", "login": "example-user"},
                "fields": {
                    "nodes": [
                        {
                            "id": "status-field",
                            "name": "Status",
                            "options": [
                                {"id": "ready", "name": "Ready"},
                                {"id": "done", "name": "Done"},
                            ],
                        }
                    ],
                    "pageInfo": {"hasNextPage": False},
                },
            },
            "content": {
                "number": 42,
                "state": "OPEN",
                "repository": {"nameWithOwner": "example/project"},
            },
            "fieldValues": {
                "nodes": [],
                "pageInfo": {"hasNextPage": False},
            },
        }
    }
    requested = []

    def unavailable_repository(repository, installation_id):
        requested.append((repository, installation_id))
        return {"full_name": "another/repository"}

    client.get_repository = unavailable_repository
    try:
        with pytest.raises(ValueError, match="not accessible to this installation"):
            client.get_project_item("PVTI_item", 987)
    finally:
        client.close()
    assert requested == [("example/project", 987)]


def test_git_data_and_pull_request_calls_use_non_force_installation_api(tmp_path):
    requests = []

    def pull_request(body="Proposal"):
        return {
            "id": 9001,
            "number": 17,
            "state": "open",
            "body": body,
            "html_url": "https://github.example/example/project/pull/17",
            "repository": {"full_name": "example/project"},
            "head": {
                "ref": "codefactory-task-abc",
                "sha": "task-head",
                "repo": {"full_name": "example/project"},
            },
            "base": {
                "ref": "main",
                "sha": "base-commit",
                "repo": {"full_name": "example/project"},
            },
        }

    def handle(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "installation-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        assert request.headers["Authorization"] == "token installation-token"
        if path == "/repos/example/project":
            return httpx.Response(
                200,
                json={"full_name": "example/project", "default_branch": "main"},
            )
        if path == "/repos/example/project/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base-commit"}})
        if path == "/repos/example/project/git/commits/base-commit":
            return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
        if path == "/repos/example/project/git/trees/base-tree":
            return httpx.Response(
                200,
                json={"truncated": False, "tree": []},
            )
        if path == "/repos/example/project/git/blobs":
            return httpx.Response(201, json={"sha": "blob-sha"})
        if path == "/repos/example/project/git/trees":
            return httpx.Response(201, json={"sha": "tree-sha"})
        if path == "/repos/example/project/git/commits":
            return httpx.Response(201, json={"sha": "task-commit"})
        if path == "/repos/example/project/git/refs":
            return httpx.Response(201, json={})
        if path == "/repos/example/project/git/refs/heads/codefactory-task-abc":
            return httpx.Response(200, json={})
        if path == "/repos/example/project/pulls":
            if request.method == "POST":
                return httpx.Response(201, json=pull_request())
            return httpx.Response(200, json=[pull_request()])
        if path == "/repos/example/project/pulls/17":
            if request.method == "PATCH":
                body = json.loads(request.content)["body"]
                return httpx.Response(200, json=pull_request(body))
            return httpx.Response(200, json=pull_request())
        raise AssertionError(f"unexpected GitHub request: {request.method} {path}")

    client, _ = _client(tmp_path, httpx.MockTransport(handle))
    try:
        assert client.get_repository("example/project", 654)["default_branch"] == "main"
        assert (
            client.get_ref("example/project", "main", 654)["object"]["sha"]
            == "base-commit"
        )
        assert (
            client.get_commit("example/project", "base-commit", 654)["tree"]["sha"]
            == "base-tree"
        )
        client.get_tree("example/project", "base-tree", 654)
        assert client.create_blob("example/project", "text", 654)["sha"] == "blob-sha"
        assert (
            client.create_tree("example/project", "base-tree", [], 654)["sha"]
            == "tree-sha"
        )
        assert (
            client.create_commit(
                "example/project", "message", "tree-sha", "base-commit", 654
            )["sha"]
            == "task-commit"
        )
        client.create_ref("example/project", "codefactory-task-abc", "task-commit", 654)
        client.update_ref("example/project", "codefactory-task-abc", "task-commit", 654)
        assert (
            client.get_pull_request("example/project", 17, 654)["pull_request_id"]
            == "9001"
        )
        assert client.get_pull_request("example/project", 17, 654)["head_sha"] == (
            "task-head"
        )
        assert client.get_pull_request("example/project", 17, 654)["base_sha"] == (
            "base-commit"
        )
        assert (
            client.find_pull_requests(
                "example/project", "codefactory-task-abc", "main", 654
            )[0]["head"]
            == "codefactory-task-abc"
        )
        assert (
            client.create_pull_request(
                repository="example/project",
                title="Task",
                body="Proposal",
                head="codefactory-task-abc",
                base="main",
                installation_id=654,
            )["pull_request_id"]
            == "9001"
        )
        assert (
            client.update_pull_request_body(
                "example/project", 17, "Proposal\n\nCloses example/project#17", 654
            )["body"]
            == "Proposal\n\nCloses example/project#17"
        )
    finally:
        client.close()

    update = next(request for request in requests if request.method == "PATCH")
    assert json.loads(update.content) == {"sha": "task-commit", "force": False}
    body_update = next(
        request
        for request in requests
        if request.method == "PATCH" and request.url.path.endswith("/pulls/17")
    )
    assert json.loads(body_update.content) == {
        "body": "Proposal\n\nCloses example/project#17"
    }
    blob = next(
        request for request in requests if request.url.path.endswith("/git/blobs")
    )
    assert json.loads(blob.content) == {"content": "dGV4dA==", "encoding": "base64"}
    commit = next(
        request for request in requests if request.url.path.endswith("/git/commits")
    )
    assert json.loads(commit.content)["parents"] == ["base-commit"]
