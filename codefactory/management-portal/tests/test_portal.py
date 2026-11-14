import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from jsonschema import Draft202012Validator
from fastapi.testclient import TestClient
from management_portal.auth import (
    DASHBOARD_STATE_COOKIE,
    DASHBOARD_SESSION_SECONDS,
    DASHBOARD_STATE_SECONDS,
    GITHUB_ORGANIZATION,
)
from management_portal.host import create_app
from management_portal.preview import (
    _is_loopback_client,
    create_app as create_preview_app,
)
from management_portal.router import InferenceInstanceCreatePayload
from management_portal.settings import GITHUB_OAUTH_CALLBACK_URL, PortalSettings

OAUTH_CLIENT_SECRET = "oauth-client-secret-marker"
OAUTH_ACCESS_TOKEN = "oauth-access-token-marker"
SESSION_SIGNING_KEY = "dashboard-session-signing-key-test-value"
WORKFLOW_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "openapi"
    / "management-portal.json"
)


def _create_app(tmp_path, *, oauth=True):
    settings = PortalSettings(
        github_oauth_client_id="oauth-client-id" if oauth else None,
        github_oauth_client_secret=OAUTH_CLIENT_SECRET if oauth else None,
        dashboard_session_signing_key=SESSION_SIGNING_KEY if oauth else None,
        internal_service_token="portal-internal-service-token",
    )
    app = create_app(settings=settings)
    app.state.oauth_http_transport = httpx.MockTransport(_oauth_response)
    app.state.github_http_transport = httpx.MockTransport(_github_response)
    app.state.langgraph_http_transport = httpx.MockTransport(_langgraph_response)
    return app


def _workflow_summary(**overrides):
    summary = {
        "task_id": "PVTI_safe-task-id",
        "issue_number": None,
        "repository": "example/project",
        "pull_request_number": 47,
        "pull_request_id": "PR_safe-id",
        "latest_event": "ready",
        "latest_event_at": "2026-11-02T12:00:00Z",
        "delivery_id": "dashboard-delivery",
        "delivery_status": "accepted",
        "status": "processed",
        "attempts": 0,
        "has_failure": False,
        "ci_readiness_status": None,
        "ci_readiness_error": None,
        "pull_request_merged": None,
        "ci_status": "unknown",
        "ci_complete": None,
    }
    return {**summary, **overrides}


def _langgraph_response(request):
    if request.url.path == "/internal/management/executions":
        return httpx.Response(200, json={"executions": []})
    return httpx.Response(
        200,
        json={
            "config": {
                "completion_timeout_seconds": 45,
            },
            "version": 0,
            "updated_at": None,
            "updated_by": None,
        },
    )


def _github_response(request):
    assert request.headers["Authorization"] == ("Bearer portal-internal-service-token")
    if request.url.path == "/internal/management/workflows":
        return httpx.Response(200, json={"workflows": []})
    return httpx.Response(404)


def _oauth_response(request):
    if request.url == "https://github.com/login/oauth/access_token":
        assert request.content.decode().find("code=authorization-code") >= 0
        return httpx.Response(
            200,
            json={"access_token": OAUTH_ACCESS_TOKEN, "scope": "read:org"},
        )
    if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
        return httpx.Response(
            200,
            json={
                "state": "active",
                "role": "member",
                "organization": {"login": GITHUB_ORGANIZATION},
            },
        )
    if request.url.path == "/user":
        return httpx.Response(200, json={"login": "approved-member"})
    return httpx.Response(404)


def _login(client):
    login_response = client.get("/auth/login", follow_redirects=False)
    authorization = urlsplit(login_response.headers["location"])
    authorization_query = parse_qs(authorization.query)
    assert authorization.scheme == "https"
    assert authorization.netloc == "github.com"
    assert authorization_query["redirect_uri"] == [GITHUB_OAUTH_CALLBACK_URL]
    assert authorization_query["scope"] == ["read:org"]
    callback_response = client.get(
        "/auth",
        params={"code": "authorization-code", "state": authorization_query["state"][0]},
        follow_redirects=False,
    )
    return login_response, callback_response


def _login_as_owner(client, app):
    def owner_oauth_response(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": "admin",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "verified-owner"})
        return _oauth_response(request)

    app.state.oauth_http_transport = httpx.MockTransport(owner_oauth_response)
    return _login(client)


def _roster_payload():
    profiles = [
        ("context", "gather_context"),
        ("planning", "create_plan"),
        ("risk", "assess_risk"),
        ("implementation", "prepare_changes"),
        ("repair", "repair_changes"),
    ]
    agents = [
        {
            "agent_id": role,
            "name": role.title(),
            "description": f"{role} profile",
            "prompt_content": "",
            "model_profile": "local_llama_cpp",
            "skill_ids": ["review_notes"] if role == "context" else [],
            "tool_profile": tool_profile,
        }
        for role, tool_profile in profiles
    ]
    return {
        "agents": agents,
        "assignments": {role: role for role, _ in profiles},
        "instance_assignments": {role: "gpu" for role, _ in profiles},
    }


def _set_cookie(response, name):
    return next(
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith(f"{name}=")
    )


def test_workflow_dashboard_api_exposes_safe_summary_only(tmp_path):
    app = _create_app(tmp_path)
    private_summary = _workflow_summary(
        status="failed",
        attempts=1,
        has_failure=True,
        delivery_id="dashboard-delivery",
    )
    github_requests = []

    def github_response(request):
        github_requests.append(request)
        return httpx.Response(200, json={"workflows": [private_summary]})

    app.state.github_http_transport = httpx.MockTransport(github_response)

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        assert callback_response.status_code == 303
        response = client.get("/api/workflows")

    assert response.status_code == 200
    assert len(github_requests) == 1
    assert github_requests[0].headers["Authorization"] == (
        "Bearer portal-internal-service-token"
    )
    workflows = response.json()["workflows"]
    contract = json.loads(WORKFLOW_SCHEMA_PATH.read_text())
    summary_schema = contract["components"]["schemas"]["WorkflowSummary"]
    Draft202012Validator(summary_schema).validate(workflows[0])
    assert workflows == [
        {**private_summary, "workflow_status": None, "waiting_for": None}
    ]
    assert "private-issue-body-marker" not in response.text
    assert "private-error-detail-marker" not in response.text
    assert OAUTH_CLIENT_SECRET not in response.text
    assert OAUTH_ACCESS_TOKEN not in response.text


def test_workflow_dashboard_preserves_ci_readiness_diagnostic(tmp_path):
    app = _create_app(tmp_path)
    summary = _workflow_summary(
        status="failed",
        attempts=8,
        has_failure=True,
        ci_readiness_status="UNKNOWN",
        ci_readiness_error="Confirm the GitHub App has Administration: read.",
    )

    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"workflows": [summary]})
    )

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        assert callback_response.status_code == 303
        response = client.get("/api/workflows")

    assert response.status_code == 200
    workflow = response.json()["workflows"][0]
    assert workflow["ci_readiness_status"] == "UNKNOWN"
    assert workflow["ci_readiness_error"] == summary["ci_readiness_error"]


def test_workflow_dashboard_reports_observed_ci_and_merge_status(tmp_path):
    app = _create_app(tmp_path)
    summary = _workflow_summary(
        latest_event="merged",
        delivery_id="workflow-status-delivery",
        pull_request_merged=True,
        ci_status="success",
        ci_complete=True,
    )
    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"workflows": [summary]})
    )

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        assert callback_response.status_code == 303
        response = client.get("/api/workflows")

    assert response.status_code == 200
    workflow = response.json()["workflows"][0]
    contract = json.loads(WORKFLOW_SCHEMA_PATH.read_text())
    summary_schema = contract["components"]["schemas"]["WorkflowSummary"]
    Draft202012Validator(summary_schema).validate(workflow)
    assert workflow["latest_event"] == "merged"
    assert workflow["delivery_id"] == "workflow-status-delivery"
    assert workflow["delivery_status"] == "accepted"
    assert workflow["pull_request_merged"] is True
    assert workflow["ci_status"] == "success"
    assert workflow["ci_complete"] is True


def test_review_changes_requested_workflow_is_projected_and_labeled(tmp_path):
    app = _create_app(tmp_path)
    summary = _workflow_summary(latest_event="review_changes_requested")
    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"workflows": [summary]})
    )

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        response = client.get("/api/workflows")
        script = client.get("/management-portal/assets/portal.js")

    assert response.status_code == 200
    workflow = response.json()["workflows"][0]
    contract = json.loads(WORKFLOW_SCHEMA_PATH.read_text())
    summary_schema = contract["components"]["schemas"]["WorkflowSummary"]
    Draft202012Validator(summary_schema).validate(workflow)
    assert workflow["latest_event"] == "review_changes_requested"
    assert "review_changes_requested: 'Review changes requested'" in script.text
    assert "repair_unresolved: 'Needs reviewer feedback'" in script.text
    assert "human_feedback: 'human feedback'" in script.text
    assert "readableState(workflow.latest_event, latestEventLabels)" in script.text


def test_workflow_dashboard_projects_lifecycle_separately_from_queue_status(tmp_path):
    app = _create_app(tmp_path)
    summary = _workflow_summary(
        task_id="PVTI_lADOE2vr3s4BpgD7zhFiGco",
        latest_event="review_changes_requested",
        status="processed",
    )
    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"workflows": [summary]})
    )
    execution_requests = []

    def langgraph_response(request):
        if request.url.path == "/internal/management/executions":
            execution_requests.append(request)
            return httpx.Response(
                200,
                json={
                    "executions": [
                        {
                            "thread_id": summary["task_id"],
                            "workflow_status": "repair_unresolved",
                            "waiting_for": "human_feedback",
                        }
                    ]
                },
            )
        return _langgraph_response(request)

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        response = client.get("/api/workflows")
        dashboard = client.get("/")
        script = client.get("/management-portal/assets/portal.js")

    assert response.status_code == 200
    workflow = response.json()["workflows"][0]
    assert workflow["workflow_status"] == "repair_unresolved"
    assert workflow["waiting_for"] == "human_feedback"
    assert workflow["status"] == "processed"
    assert len(execution_requests) == 1
    assert execution_requests[0].url.params["limit"] == "50"
    assert "<th>Workflow status</th>" in dashboard.text
    assert "<th>Waiting for</th>" in dashboard.text
    assert "<th>Queue status</th>" in dashboard.text
    assert "repair_unresolved: 'Needs reviewer feedback'" in script.text
    assert "human_feedback: 'human feedback'" in script.text
    assert "const queueStatus = cell(row, queueLabel);" in script.text
    assert "workflow.ci_readiness_status" in script.text
    assert "workflow.workflow_status === 'repair_unresolved'" in script.text
    assert (
        "if (workflow.workflow_status === 'repair_unresolved') appendReviewLink(lifecycleStatus, workflow);"
        in script.text
    )
    assert (
        "pullRequestUrl(workflow.repository, workflow.pull_request_number)"
        in script.text
    )
    assert "function appendReviewLink(target, workflow)" in script.text
    link_helper = script.text.split("function appendReviewLink(target, workflow) {", 1)[
        1
    ].split("\n}", 1)[0]
    assert "workflow.workflow_status" not in link_helper
    assert "appendReviewLink(lifecycleStatus, workflow)" in script.text
    assert (
        "appendReviewLink(executionStatus, workflowsByTaskId.get(execution.thread_id))"
        in script.text
    )
    assert "reviewLink.textContent = 'Review feedback'" in script.text
    assert "reviewLink.href = reviewUrl" in script.text
    assert (
        "https://github.com/${repositoryParts.map(encodeURIComponent).join('/')}/pull/${pullRequestNumber}"
        in script.text
    )


def test_execution_flow_distinguishes_unresolved_repair_from_merge_wait(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        script = client.get("/management-portal/assets/portal.js")

    assert script.status_code == 200
    assert "human_feedback: 'repair'" in script.text
    assert "typeof checkpoint.event_type === 'string'" in script.text
    assert "checkpoint.event_type === newerCheckpoint.event_type" in script.text
    assert "newerCheckpoint.step > checkpoint.step" in script.text
    assert "latest.workflow_status === 'repair_unresolved'" in script.text
    assert "latest.waiting_for === 'human_feedback'" in script.text
    assert "status = 'Needs reviewer feedback'" in script.text
    assert (
        "appendReviewLink(nodeStatus, workflowsByTaskId.get(detail.thread_id))"
        in script.text
    )
    assert "Clarify the requested changes in a new review to continue." in script.text
    assert "human_merge: 'human_merge_boundary'" in script.text
    assert script.text.index("else if (waitingNode === nodeId)") < script.text.index(
        "else if (completedNodes.has(nodeId))"
    )
    assert "awaiting_human_merge: 'Waiting for a human merge'" in script.text


def test_execution_flow_shows_completed_stages_and_current_phase_only(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        script = client.get("/management-portal/assets/portal.js")

    assert script.status_code == 200
    assert "status = 'Complete'" in script.text
    assert (
        "if (!['complete', 'waiting', 'stopped'].includes(statusClass)) continue;"
        in script.text
    )
    assert "if (visibleNodeIds.has(nodeId)) continue;" in script.text
    assert "if (!list.children.length) continue;" in script.text
    assert "Not reached" not in script.text
    assert "Up next" not in script.text


def test_workflow_dashboard_caps_workflow_summaries_at_100(tmp_path):
    app = _create_app(tmp_path)
    summaries = [_workflow_summary(task_id=f"task-{index}") for index in range(101)]
    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"workflows": summaries})
    )

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        response = client.get("/api/workflows")

    assert response.status_code == 200
    workflows = response.json()["workflows"]
    assert len(workflows) == 100
    assert workflows[0]["task_id"] == "task-0"
    assert workflows[-1]["task_id"] == "task-99"


def test_workflow_retry_requires_owner_and_same_origin(tmp_path):
    app = _create_app(tmp_path)
    github_requests = []

    def github_response(request):
        github_requests.append(request)
        return httpx.Response(200, json={"requeued": True})

    app.state.github_http_transport = httpx.MockTransport(github_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        member_retry = client.post(
            "/api/workflows/PVTI_safe-task-id/retry",
            headers={"origin": "https://testserver"},
        )

    assert member_retry.status_code == 403
    assert github_requests == []

    def owner_oauth_response(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": "admin",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "verified-owner"})
        return _oauth_response(request)

    app = _create_app(tmp_path)
    app.state.oauth_http_transport = httpx.MockTransport(owner_oauth_response)
    app.state.github_http_transport = httpx.MockTransport(github_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        cross_origin = client.post(
            "/api/workflows/PVTI_safe-task-id/retry",
            headers={"origin": "https://attacker.example"},
        )
        retried = client.post(
            "/api/workflows/PVTI_safe-task-id/retry",
            headers={"origin": "https://testserver"},
        )

    assert cross_origin.status_code == 403
    assert retried.status_code == 200
    assert retried.json() == {"requeued": True}
    assert len(github_requests) == 1
    assert github_requests[0].method == "POST"
    assert github_requests[0].url.path == (
        "/internal/management/workflows/PVTI_safe-task-id/retry"
    )
    assert github_requests[0].headers["Authorization"] == (
        "Bearer portal-internal-service-token"
    )


def test_workflow_retry_hides_upstream_failure_details(tmp_path):
    app = _create_app(tmp_path)
    sensitive_error = "private-upstream-error-marker"

    def owner_oauth_response(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": "admin",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "verified-owner"})
        return _oauth_response(request)

    app.state.oauth_http_transport = httpx.MockTransport(owner_oauth_response)
    app.state.github_http_transport = httpx.MockTransport(
        lambda _request: httpx.Response(409, text=sensitive_error)
    )
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        response = client.post(
            "/api/workflows/PVTI_safe-task-id/retry",
            headers={"origin": "https://testserver"},
        )

    assert response.status_code == 409
    assert response.json() == {"detail": "workflow is not eligible for retry"}
    assert sensitive_error not in response.text


def test_no_ci_resolution_requires_owner_and_same_origin(tmp_path):
    app = _create_app(tmp_path)
    forwarded = []

    def owner_oauth_response(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": "admin",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "verified-owner"})
        return _oauth_response(request)

    def langgraph_response(request):
        forwarded.append(request)
        return httpx.Response(200, json={"resolved": True})

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        member = client.post(
            "/api/executions/PVTI_safe-task-id/resolve-no-ci",
            headers={"origin": "https://testserver"},
        )

    assert member.status_code == 403
    assert forwarded == []

    app = _create_app(tmp_path)
    app.state.oauth_http_transport = httpx.MockTransport(owner_oauth_response)
    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        cross_origin = client.post(
            "/api/executions/PVTI_safe-task-id/resolve-no-ci",
            headers={"origin": "https://attacker.example"},
        )
        resolved = client.post(
            "/api/executions/PVTI_safe-task-id/resolve-no-ci",
            headers={"origin": "https://testserver"},
        )

    assert cross_origin.status_code == 403
    assert resolved.status_code == 200
    assert resolved.json() == {"resolved": True}
    assert len(forwarded) == 1
    assert forwarded[0].method == "POST"
    assert forwarded[0].url.path == (
        "/internal/management/executions/PVTI_safe-task-id/resolve-no-ci"
    )
    assert forwarded[0].headers["Authorization"] == (
        "Bearer portal-internal-service-token"
    )
    assert json.loads(forwarded[0].content) == {
        "actor": "verified-owner",
        "decision": "proceed_without_ci",
    }


def test_workflow_dashboard_page_is_served_by_management_portal(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        assert callback_response.status_code == 303
        response = client.get("/")
        settings_page = client.get("/settings")
        inference_page = client.get("/inference")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Codefactory workflow state" in response.text
    for page in (response, settings_page, inference_page):
        assert page.text.index('href="/inference"') < page.text.index(
            'href="/settings"'
        )
    assert "/management-portal/assets/portal.css" in response.text
    assert "/management-portal/assets/portal.js" in response.text
    assert 'id="live-status"' in response.text
    assert 'id="refresh" type="button">Refresh</button>' in response.text
    assert response.text.count('id="refresh"') == 1
    assert (
        response.text.index("</header>")
        < response.text.index('class="dashboard-status"')
        < response.text.index('<section aria-labelledby="execution-heading"')
    )
    assert "/settings" in response.text
    assert 'href="/inference">Inference</a>' in response.text
    assert 'href="/" aria-current="page"' in response.text
    assert "agent-config-form" not in response.text
    assert settings_page.status_code == 200
    assert "LangGraph configuration" in settings_page.text
    assert 'href="/settings" aria-current="page"' in settings_page.text
    assert 'href="/inference">Inference</a>' in settings_page.text
    assert settings_page.text.index(
        'id="agent-roster-heading"'
    ) < settings_page.text.index('id="agent-config-heading"')
    assert "agent-config-form" in settings_page.text
    assert "inference-instance-create-form" not in settings_page.text
    assert "inference-metrics-body" not in settings_page.text

    assert inference_page.status_code == 200
    assert "Inference configuration" in inference_page.text
    assert 'href="/inference" aria-current="page"' in inference_page.text
    assert 'href="/settings">LangGraph</a>' in inference_page.text
    assert (
        inference_page.text.index('id="inference-metrics-body"')
        < inference_page.text.index('id="inference-instance-create-form"')
        < inference_page.text.index('id="model-download-form"')
    )
    assert 'id="inference-instance-template"' in inference_page.text
    assert 'id="inference-instance-create-form"' in inference_page.text
    assert 'name="instance_id"' not in inference_page.text
    assert 'id="new-inference-instance-id"' not in inference_page.text
    assert "Instance ID" not in inference_page.text
    assert "You can edit it" not in inference_page.text
    assert 'class="delete-inference-instance"' in inference_page.text
    assert 'class="workload-status"' not in inference_page.text
    assert ">Status</th>" in inference_page.text
    assert (
        'id="context-size-help" class="field-tooltip" role="tooltip"'
        in inference_page.text
    )
    assert "Saved context:" not in inference_page.text
    assert 'class="rollout-status"' not in inference_page.text
    assert 'name="context_size"' in inference_page.text
    assert (
        'class="apply-context-size" type="button" disabled>Apply context</button>'
        in inference_page.text
    )
    assert ">Create</button>" in inference_page.text
    assert inference_page.text.index(">Create</button>") < inference_page.text.index(
        ">Download</button>"
    )
    assert 'id="new-inference-create-status"' in inference_page.text
    assert 'aria-describedby="new-inference-create-status"' in inference_page.text
    assert 'name="cpu_enabled"' in inference_page.text
    assert 'id="new-inference-gpu-options"' in inference_page.text
    assert 'name="compute_type"' not in inference_page.text
    assert 'name="gpu_count"' not in inference_page.text
    assert 'id="inference-resource-availability"' in inference_page.text
    assert "logical allocation units, not card identities" in inference_page.text
    assert 'id="model-download-form"' in inference_page.text
    assert 'id="model-download-instance"' not in inference_page.text
    assert "Download to shared storage" in inference_page.text
    assert "Instance to update" not in inference_page.text
    assert '<label for="model-download-filename">Save as</label>' in inference_page.text
    assert (
        '<label for="model-download-url">Hugging Face model file URL</label>'
        in inference_page.text
    )
    assert (
        'class="download-model" type="submit" disabled>Download</button>'
        in inference_page.text
    )
    assert "Loading model catalog..." in inference_page.text
    assert (
        inference_page.text.index('id="model-catalog-status"')
        < inference_page.text.index('<div class="shared-download-fields">')
        < inference_page.text.index("Hugging Face model file URL")
        < inference_page.text.index("Save as")
        < inference_page.text.index(">Download</button>")
        < inference_page.text.index('id="download-status"')
    )
    assert "No download requested." in inference_page.text
    assert "added to shared storage" in inference_page.text
    assert (
        "Assign it to an instance separately with Apply model." in inference_page.text
    )
    assert (
        inference_page.text.index("Hugging Face model file URL")
        < inference_page.text.index("Save as")
        < inference_page.text.index(">Download</button>")
    )
    assert 'id="model-catalog-status"' in inference_page.text
    assert 'id="toast-region"' in settings_page.text
    assert 'id="toast-region"' in inference_page.text
    assert inference_page.text.count('class="download-model"') == 1
    assert 'name="model_filename"' in inference_page.text
    assert (
        '<select id="model-filename" class="instance-model-input" name="model_filename"'
        in inference_page.text
    )
    assert 'name="model_url"' in inference_page.text
    assert 'name="model_sha256"' not in inference_page.text
    assert 'data-instance="gpu"' not in inference_page.text
    assert "CPU / GPU" not in inference_page.text
    assert "RAM / VRAM" in inference_page.text
    assert ">Sampled</th>" not in inference_page.text
    assert 'id="inference-metrics-body"' in inference_page.text
    assert 'id="model-profile"' not in inference_page.text
    assert "/management-portal/assets/settings.js" in settings_page.text
    assert 'id="roster-summary"' in settings_page.text
    assert 'id="add-profile-role"' in settings_page.text
    assert 'id="roster-document"' not in settings_page.text

    script = client.get("/management-portal/assets/portal.js")
    settings_script = client.get("/management-portal/assets/settings.js")
    stylesheet = client.get("/management-portal/assets/portal.css")
    assert (
        script.status_code
        == settings_script.status_code
        == stylesheet.status_code
        == 200
    )
    assert (
        "grid-template-columns: minmax(0, 2fr) minmax(160px, 1fr) auto;"
        in stylesheet.text
    )
    assert ".model-catalog-status {\n    margin: 0 0 12px;\n}" in stylesheet.text
    assert (
        ".shared-download-fields {\n"
        "        align-items: stretch;\n"
        "        grid-template-columns: minmax(0, 1fr);\n"
        "        grid-template-areas:\n"
        '            "url"\n'
        '            "help"\n'
        '            "filename"\n'
        '            "download";\n'
        "    }" in stylesheet.text
    )
    assert (
        "align-items: stretch;\n        grid-template-columns: minmax(0, 1fr);"
        in stylesheet.text
    )
    assert "data-role-assignment" in settings_script.text
    assert "createProfileEditor" in settings_script.text
    assert "async function saveInferenceContext(form)" in settings_script.text
    assert (
        "Applying context size; workload restart is in progress."
        in settings_script.text
    )
    assert "Context size applied; workload restart completed." in settings_script.text
    assert "syncInferenceInstanceForms" in settings_script.text
    assert "async function createInferenceInstance(event)" in settings_script.text
    assert "async function deleteInferenceInstance(instanceId)" in settings_script.text
    delete_state = settings_script.text.split(
        "function updateInferenceDeleteState(form)", 1
    )[1].split("function updateInferenceCreateState()", 1)[0]
    assert "button.disabled = !canEditInference || active || deleting;" in delete_state
    assert "workloadStatus !== 'ready'" not in delete_state
    assert "Workload deletion is already in progress." in delete_state
    assert "method: 'POST'" in settings_script.text
    assert "method: 'DELETE'" in settings_script.text
    assert (
        "function renderModelSelection(form, selectedFilename)" in settings_script.text
    )
    assert "select.value = selectedFilename" in settings_script.text
    assert "(missing from shared model storage)" in settings_script.text
    assert "Choose an available model or request its download." in settings_script.text
    assert "Checking Hugging Face file metadata..." in settings_script.text
    assert "function suggestModelFilenameFromUrl()" in settings_script.text
    assert "parsed.pathname.split('/').pop()" in settings_script.text
    assert "decodeURIComponent(encodedBasename || '')" in settings_script.text
    assert "if (!modelDownloadFilenameManuallyEdited)" in settings_script.text
    assert "modelDownloadFilenameManuallyEdited = true" in settings_script.text
    request_handler = settings_script.text.split(
        "async function requestInferenceModelDownload(event)", 1
    )[1].split("async function pollInferenceDownloads()", 1)[0]
    assert request_handler.index(
        "showDownloadStatus('resolving')"
    ) < request_handler.index("await fetch('/api/inference-model-downloads'")
    assert "Hugging Face file could not be verified." in settings_script.text
    assert "Download queued; checksum metadata verified." in settings_script.text
    assert "downloadStatus.textContent = message;" in settings_script.text
    assert (
        "fetch(`/api/inference-model-downloads/${download.requestId}`"
        in settings_script.text
    )
    assert "async function restoreActiveModelDownload()" in settings_script.text
    assert "fetch('/api/inference-model-downloads/active'" in settings_script.text
    assert "restoreActiveModelDownload();" in settings_script.text
    restore_handler = settings_script.text.split(
        "async function restoreActiveModelDownload()", 1
    )[1].split("async function requestInferenceModelDownload", 1)[0]
    assert "if (!canEditInference) return;" in restore_handler
    assert "modelFilename: record.request.model_filename" in restore_handler
    assert "record.request.model_url" not in restore_handler
    assert "loadInferenceInstances().then(() =>" in settings_script.text
    assert "workloadActive" in settings_script.text
    assert (
        "if (downloadBecameTerminal || rolloutActive || workloadActive)"
        in settings_script.text
    )
    assert "function showToast(message, state = 'info')" in settings_script.text
    assert "CPU: ${cpu} | GPU: ${gpu}" not in settings_script.text
    assert "hasGpu ? `RAM: ${ram} | VRAM: ${used} / ${total}`" in settings_script.text
    assert (
        "RAM request: ${form?.dataset.memoryRequestGiB || 'Unknown'} GiB"
        in settings_script.text
    )
    assert "className = 'inference-status-details'" in settings_script.text
    assert "statusDetails.append(statusSummary, statusDetail)" in settings_script.text
    assert "document.createElement('details')" in settings_script.text
    assert "document.createElement('summary')" in settings_script.text
    assert (
        "GPU VRAM availability: unavailable; eligible-node VRAM inventory is not exposed."
        in settings_script.text
    )
    assert (
        ".inference-instance-toggle {\n    background: transparent;" in stylesheet.text
    )
    assert ".inference-instance-details>td {\n    padding: 0;" in stylesheet.text
    assert ".inference-instance-title-row .delete-inference-instance" in stylesheet.text
    assert "margin-left: auto;" in stylesheet.text
    assert (
        "display: flex;\n    flex-direction: column;\n    gap: 16px;" in stylesheet.text
    )
    assert (
        ".inference-model-config .config-controls input {\n    flex-basis: auto;"
        in stylesheet.text
    )
    assert ".config-controls input {\n    flex: 0 1 520px;" in stylesheet.text
    assert "#completion-timeout {\n    max-width: 180px;" in stylesheet.text
    assert "Save roster" in settings_page.text
    assert ":focus-visible {" in stylesheet.text
    assert "No workflow records are available yet." in script.text
    assert "Workflow state is unavailable." in script.text
    assert "fetch('/api/workflows'" in script.text
    assert "window.setInterval" in script.text
    assert "refreshIntervalMs = 5000" in script.text
    assert "visibilitychange" in script.text
    assert "cache: 'no-store'" in script.text
    assert "workflowFlowNodes" in script.text
    assert "workflowFlowLanes" in script.text
    assert "No CI result received yet" in script.text
    assert "Waiting for a human merge" in script.text
    assert "Completed" in script.text
    assert "renderExecutionFlow" in script.text
    assert "flow-node-status" in script.text
    assert "CI failure" in script.text
    assert "human-merge boundary" in script.text
    assert "flow-lane-nodes" in stylesheet.text
    assert "workflow.status === 'failed'" in script.text
    assert "/api/workflows/" in script.text
    assert "No CI checks found: owner acknowledgement required" in script.text
    assert "Acknowledge no CI" in script.text
    assert "does not bypass CI or allow task completion" in script.text
    assert "Successful CI is still required for completion." in script.text
    assert "resolve-no-ci" in script.text
    assert "Audited no-CI acknowledgement (recorded decision:" in script.text
    assert "#f3f6f5" in stylesheet.text


def test_inference_gpu_resources_use_accessible_compact_checkbox_picker(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        inference_page = client.get("/inference")
        settings_script = client.get("/management-portal/assets/settings.js")
        stylesheet = client.get("/management-portal/assets/portal.css")

    assert inference_page.status_code == 200
    assert settings_script.status_code == stylesheet.status_code == 200
    assert (
        '<label for="new-inference-gpu-toggle">Resources</label>' in inference_page.text
    )
    assert 'id="new-inference-gpu-toggle"' in inference_page.text
    assert 'aria-expanded="false"' in inference_page.text
    assert 'aria-controls="new-inference-gpu-panel"' in inference_page.text
    assert 'id="new-inference-gpu-panel"' in inference_page.text
    assert 'class="gpu-selection-panel"' in inference_page.text
    assert 'aria-label="Resources"' in inference_page.text
    assert "<legend>Resources</legend>" in inference_page.text
    assert '<details id="new-inference-gpu-selection"' not in inference_page.text
    resource_panel = inference_page.text.split('id="new-inference-gpu-panel"', 1)[
        1
    ].split("</fieldset>", 1)[0]
    assert 'id="new-inference-cpu-enabled"' in resource_panel

    script = settings_script.text
    compute_controls = script.split("function updateInferenceComputeControls()", 1)[
        1
    ].split("function setGpuSelectionOpen", 1)[0]
    assert "querySelectorAll('input:checked').length" in compute_controls
    assert (
        "newInferenceThreads.disabled = !canEditInference || !cpuEnabled"
        in compute_controls
    )
    assert "newInferenceMemoryField.hidden = !cpuEnabled" in compute_controls
    assert "newInferenceMemoryRequest.required = cpuEnabled" in compute_controls
    assert (
        "newInferenceMemoryRequest.disabled = !canEditInference || !cpuEnabled"
        in compute_controls
    )
    assert "newInferenceMemoryRequest.max = '128'" in compute_controls
    create_state = script.split("function updateInferenceCreateState()", 1)[1].split(
        "function generateInferenceInstanceId()", 1
    )[0]
    assert "cpuEnabled && (!Number.isInteger(memoryRequestGiB)" in create_state
    assert "newInferenceGpuToggle.disabled = !canEditInference" in compute_controls
    picker_controls = script.split("function setGpuSelectionOpen", 1)[1].split(
        "function renderGpuOptions", 1
    )[0]
    assert "newInferenceGpuPanel.hidden = !open" in picker_controls
    assert (
        "newInferenceGpuToggle.setAttribute('aria-expanded', String(open))"
        in picker_controls
    )
    assert (
        "newInferenceGpuPanel.querySelector('input:not(:disabled)')?.focus()"
        in picker_controls
    )
    assert "event.key === 'Escape'" in picker_controls
    assert "setGpuSelectionOpen(false, true)" in picker_controls
    assert "newInferenceGpuSelection.contains(event.relatedTarget)" in script
    assert "newInferenceGpuSelection.contains(event.target)" in script
    create_handler = script.split("async function createInferenceInstance(event)", 1)[
        1
    ].split("async function deleteInferenceInstance", 1)[0]
    assert (
        "const gpuCount = newInferenceGpuOptions.querySelectorAll('input:checked').length;"
        in create_handler
    )
    assert "gpu_count: gpuCount" in create_handler
    assert (
        "newInferenceCpuEnabled.checked\n                    ? { memory_request_gib:"
        in create_handler
    )

    panel_style = stylesheet.text.split(".gpu-selection-panel {", 1)[1].split("}", 1)[0]
    assert "position: absolute;" in panel_style
    assert "max-height: min(320px, 60vh);" in panel_style
    assert "max-width: calc(100vw - 48px);" in panel_style
    assert ".gpu-selection-panel[hidden] {\n    display: none;" in stylesheet.text


def test_inference_model_selection_builds_accessible_single_choice_dropdown(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        inference_page = client.get("/inference")
        settings_script = client.get("/management-portal/assets/settings.js")

    assert inference_page.status_code == settings_script.status_code == 200
    assert 'name="context_size" type="number"' in inference_page.text
    assert 'name="threads" type="number"' in inference_page.text
    assert (
        'id="new-inference-threads" name="threads" type="number" min="1" step="1"'
        in inference_page.text
    )
    assert 'name="cpu_enabled"' in inference_page.text
    assert 'id="new-inference-gpu-options"' in inference_page.text
    assert 'max="131072"' in inference_page.text
    assert "Configured / requested" in inference_page.text
    assert "RAM / VRAM usage" in inference_page.text
    assert 'placeholder="7k4m2q9r5x"' not in inference_page.text
    assert "instanceId.startsWith('gpu')" not in settings_script.text
    assert "cpu_enabled: newInferenceCpuEnabled.checked" in settings_script.text
    assert (
        "newInferenceThreads.disabled = !canEditInference || !cpuEnabled"
        in settings_script.text
    )
    assert (
        "newInferenceThreads.disabled = !canEditInference;" not in settings_script.text
    )
    assert "'/api/inference-capabilities'" in settings_script.text
    assert "context_size: Number(newInferenceContextSize.value)" in settings_script.text
    assert (
        "newInferenceCreateStatus.textContent = reason || 'Ready to create.'"
        in settings_script.text
    )
    assert (
        "Context size must be an integer from 512 to ${maximumContextSize.toLocaleString()} tokens for the selected resources."
        in settings_script.text
    )
    assert (
        "const maximumContextSize = gpuCount > 0 ? 131072 : 65536;"
        in settings_script.text
    )
    assert (
        "Kubernetes decides whether a request can be scheduled" in settings_script.text
    )
    assert "No GPU capacity is available" in settings_script.text
    assert (
        "Inference runtime could not allocate memory for this context."
        in settings_script.text
    )
    assert (
        "Insufficient CPU is available on eligible nodes. Lower the CPU thread request and recreate the workload."
        in settings_script.text
    )
    assert (
        "Insufficient memory is available on eligible nodes. Lower the RAM request and recreate the workload."
        in settings_script.text
    )
    assert "newInferenceThreads.removeAttribute('max')" in settings_script.text
    assert "const safeError = error ===" in settings_script.text
    assert "else if (cpuEnabled && (!Number.isInteger(threads)" in settings_script.text
    assert (
        "...(newInferenceCpuEnabled.checked ? { threads: Number(newInferenceThreads.value) } : {})"
        in settings_script.text
    )
    select_markup = inference_page.text.split('<select id="model-filename"', 1)[
        1
    ].split("</select>", 1)[0]
    assert 'name="model_filename"' in select_markup
    assert "required" in select_markup
    assert 'size="1"' in select_markup
    assert "multiple" not in select_markup
    assert '<button type="submit" disabled>Apply model</button>' in inference_page.text
    assert (
        'class="apply-model-help audit-line" role="status" aria-live="polite"'
        in inference_page.text
    )

    create_form = settings_script.text.split(
        "function createInferenceInstanceForm(instanceId)", 1
    )[1].split("function renderModelSelection", 1)[0]
    assert "selectionStatus.id = `${prefix}-model-selection-status`" in create_form
    assert (
        "form.elements.model_filename.setAttribute('aria-describedby', selectionStatus.id)"
        in create_form
    )
    assert "applyButton.textContent = 'Apply model'" in create_form
    assert "applyButton.setAttribute('aria-describedby', applyHelp.id)" in create_form

    save_state = settings_script.text.split(
        "function updateInferenceSaveState(form)", 1
    )[1].split("function updateInferenceContextState(form)", 1)[0]
    assert "(unchanged && status === 'ready')" in save_state
    assert "status = form.dataset.rolloutStatus || 'not_requested'" in save_state
    assert "|| unchanged" not in save_state
    assert (
        "This filename is already selected. Choose a different available model to enable Apply model."
        in save_state
    )
    assert (
        "No rollout has been requested for this selection. Apply model to request one."
        in save_state
    )
    assert "The previous rollout failed. Apply model to retry." in save_state

    render_selection = settings_script.text.split(
        "function renderModelSelection(form, selectedFilename)", 1
    )[1].split("function syncInferenceInstanceForms", 1)[0]
    assert "document.createElement('option')" in render_selection
    assert "option.value = filename" in render_selection
    assert "option.textContent = filename" in render_selection
    assert "select.append(option)" in render_selection


def test_inference_gpu_create_payload_accepts_context_131072():
    payload = {
        "instance_id": "ab234567cd",
        "gpu_count": 2,
        "cpu_enabled": False,
        "model_filename": "Ornith-1.5-35B-Q4_K_M.gguf",
        "memory_request_gib": 8,
        "context_size": 131072,
    }

    created_config = InferenceInstanceCreatePayload.model_validate(payload)

    assert created_config.instance_id == "ab234567cd"
    assert created_config.gpu_count == 2
    assert created_config.cpu_enabled is False
    assert created_config.memory_request_gib is None
    assert created_config.threads is None
    assert created_config.context_size == 131072


def test_inference_hybrid_create_payload_accepts_context_131072():
    payload = {
        "instance_id": "ab234567cd",
        "gpu_count": 1,
        "cpu_enabled": True,
        "model_filename": "Ornith-1.5-35B-Q4_K_M.gguf",
        "memory_request_gib": 12,
        "context_size": 131072,
        "threads": 3,
    }

    created_config = InferenceInstanceCreatePayload.model_validate(payload)

    assert created_config.context_size == 131072


def test_inference_cpu_create_payload_accepts_context_65536():
    payload = {
        "instance_id": "ef234567ab",
        "gpu_count": 0,
        "cpu_enabled": True,
        "model_filename": "Ornith-1.5-35B-Q4_K_M.gguf",
        "memory_request_gib": 8,
        "context_size": 65536,
        "threads": 2,
    }

    created_config = InferenceInstanceCreatePayload.model_validate(payload)

    assert created_config.context_size == 65536
    assert created_config.threads == 2


@pytest.mark.parametrize(
    "instance_id", ["inference-gpu-2", "ab234567c0", "AB234567CD", "ab234567c"]
)
def test_inference_create_payload_requires_ten_lowercase_base32_characters(instance_id):
    with pytest.raises(ValueError):
        InferenceInstanceCreatePayload.model_validate(
            {
                "instance_id": instance_id,
                "gpu_count": 1,
                "cpu_enabled": False,
                "model_filename": "model.gguf",
                "context_size": 1024,
            }
        )


def test_inference_create_payload_rejects_context_above_gpu_profile_limit():
    with pytest.raises(ValueError):
        InferenceInstanceCreatePayload.model_validate(
            {
                "instance_id": "ab234567cd",
                "gpu_count": 1,
                "cpu_enabled": False,
                "model_filename": "model.gguf",
                "context_size": 131073,
            }
        )


def test_inference_create_payload_rejects_context_above_cpu_profile_limit():
    with pytest.raises(ValueError):
        InferenceInstanceCreatePayload.model_validate(
            {
                "instance_id": "ab234567cd",
                "gpu_count": 0,
                "cpu_enabled": True,
                "memory_request_gib": 8,
                "threads": 2,
                "model_filename": "model.gguf",
                "context_size": 65537,
            }
        )


@pytest.mark.parametrize(
    "resources",
    [
        {"gpu_count": 2, "cpu_enabled": False},
        {"gpu_count": 1, "cpu_enabled": True, "threads": 3},
        {"gpu_count": 0, "cpu_enabled": True, "threads": 16},
    ],
    ids=["gpu-only", "mixed-gpu-cpu", "cpu-only-unbounded"],
)
def test_inference_create_api_uses_ram_for_cpu_enabled_profiles(tmp_path, resources):
    app = _create_app(tmp_path)
    forwarded = []

    def langgraph_response(request):
        if request.url.path == "/internal/management/inference-models":
            return httpx.Response(200, json={"models": ["test-model.gguf"]})
        assert request.method == "POST"
        assert request.url.path == "/internal/management/inference-instances"
        body = json.loads(request.content)
        forwarded.append(body)
        config = {key: value for key, value in body.items() if key != "created_by"}
        config["memory_request_gib"] = body.get("memory_request_gib", 56)
        return httpx.Response(
            201,
            json={
                "config": config,
                "version": 1,
                "updated_at": "2026-11-08T12:00:00+00:00",
                "updated_by": "verified-owner",
            },
        )

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    payload = {
        "instance_id": "gh234567cd",
        "model_filename": "test-model.gguf",
        "memory_request_gib": 999
        if resources["gpu_count"] > 0 and not resources["cpu_enabled"]
        else 12,
        "context_size": 16384 if resources["gpu_count"] > 0 else 4096,
        **resources,
    }

    with TestClient(app, base_url="https://testserver") as client:
        _login_as_owner(client, app)
        response = client.post(
            "/api/inference-instances",
            headers={"Origin": "https://testserver"},
            json=payload,
        )

    assert response.status_code == 200, response.text
    expected_forwarded = {**payload, "created_by": "verified-owner"}
    if resources["gpu_count"] > 0 and not resources["cpu_enabled"]:
        expected_forwarded.pop("memory_request_gib")
    assert forwarded == [expected_forwarded]
    assert response.json()["config"]["memory_request_gib"] == (
        56 if resources["gpu_count"] > 0 and not resources["cpu_enabled"] else 12
    )


def test_dashboard_and_api_require_a_valid_session(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        dashboard = client.get("/", follow_redirects=False)
        settings_page = client.get("/settings", follow_redirects=False)
        inference_page = client.get("/inference", follow_redirects=False)
        api = client.get("/api/workflows")

    assert dashboard.status_code == 303
    assert dashboard.headers["location"] == "/auth/login"
    assert settings_page.status_code == 303
    assert settings_page.headers["location"] == "/auth/login"
    assert inference_page.status_code == 303
    assert inference_page.headers["location"] == "/auth/login"
    assert api.status_code == 401


def test_only_verified_organization_owner_can_update_agent_config(tmp_path):
    app = _create_app(tmp_path)
    requests = []

    def owner_oauth_response(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": "admin",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "verified-owner"})
        return _oauth_response(request)

    def langgraph_response(request):
        requests.append(request)
        assert request.headers["Authorization"] == (
            "Bearer portal-internal-service-token"
        )
        if request.url.path.endswith("/agent-config") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "config": {
                        "completion_timeout_seconds": 45,
                    },
                    "version": 0,
                    "updated_at": None,
                    "updated_by": None,
                },
            )
        if request.url.path.endswith("/agent-config") and request.method == "PUT":
            payload = json.loads(request.content)
            assert payload == {
                "completion_timeout_seconds": 60,
                "updated_by": "verified-owner",
            }
            return httpx.Response(
                200,
                json={
                    "config": {
                        "completion_timeout_seconds": 60,
                    },
                    "version": 1,
                    "updated_at": "2026-11-02T12:00:00+00:00",
                    "updated_by": "verified-owner",
                },
            )
        if request.url.path.endswith("/executions"):
            return httpx.Response(
                200,
                json={
                    "executions": [
                        {
                            "thread_id": "task-safe",
                            "checkpoint_id": "checkpoint-safe",
                            "created_at": "2026-11-02T12:00:00Z",
                            "step": 2,
                            "workflow_status": "awaiting_ci",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/task-safe"):
            return httpx.Response(
                200,
                json={
                    "thread_id": "task-safe",
                    "checkpoints": [
                        {
                            "thread_id": "task-safe",
                            "checkpoint_id": "checkpoint-safe",
                            "created_at": "2026-11-02T12:00:00Z",
                            "step": 2,
                            "workflow_status": "awaiting_ci",
                            "next_nodes": ["await_ci"],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    app.state.oauth_http_transport = httpx.MockTransport(owner_oauth_response)
    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        config = client.get("/api/agent-config")
        secret_config = client.put(
            "/api/agent-config",
            headers={"Origin": "https://testserver"},
            json={
                "completion_timeout_seconds": 60,
                "api_key": "secret-marker",
            },
        )
        cross_origin_update = client.put(
            "/api/agent-config",
            headers={"Origin": "https://attacker.example"},
            json={
                "completion_timeout_seconds": 60,
            },
        )
        updated = client.put(
            "/api/agent-config",
            headers={"Origin": "https://testserver"},
            json={
                "completion_timeout_seconds": 60,
            },
        )
        executions = client.get("/api/executions")
        detail = client.get("/api/executions/task-safe")

    assert callback_response.status_code == 303
    assert config.status_code == 200 and config.json()["can_edit"] is True
    assert secret_config.status_code == 422
    assert cross_origin_update.status_code == 403
    assert updated.status_code == 200
    assert updated.json()["updated_by"] == "verified-owner"
    assert executions.json()["executions"][0]["workflow_status"] == "awaiting_ci"
    assert detail.json()["checkpoints"][0]["step"] == 2
    assert detail.json()["checkpoints"][0]["next_nodes"] == ["await_ci"]
    assert len(requests) == 4
    assert "portal-internal-service-token" not in (
        config.text + updated.text + executions.text + detail.text
    )


def test_owner_can_view_and_update_agent_roster_through_portal(tmp_path):
    app = _create_app(tmp_path)
    requests = []
    current_roster = _roster_payload()
    current_roster["instance_assignments"] = {}
    updated_roster = _roster_payload()
    updated_roster["agents"][0]["description"] = "Updated context profile"

    def langgraph_response(request):
        requests.append(request)
        assert request.headers["Authorization"] == (
            "Bearer portal-internal-service-token"
        )
        if request.url.path.endswith("/agent-roster") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "roster": current_roster,
                    "available_instances": ["gpu", "cpu"],
                    "revision": 4,
                    "updated_at": "2026-11-02T12:00:00+00:00",
                    "updated_by": "previous-owner",
                },
            )
        if request.url.path.endswith("/agent-roster") and request.method == "PUT":
            payload = json.loads(request.content)
            assert payload == {
                "roster": updated_roster,
                "expected_revision": 4,
                "updated_by": "verified-owner",
            }
            return httpx.Response(
                200,
                json={
                    "roster": updated_roster,
                    "available_instances": ["gpu", "cpu"],
                    "revision": 5,
                    "updated_at": "2026-11-03T12:00:00+00:00",
                    "updated_by": "verified-owner",
                },
            )
        return httpx.Response(404)

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login_as_owner(client, app)
        page = client.get("/settings")
        current = client.get("/api/agent-roster")
        cross_origin = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://attacker.example"},
            json={"roster": updated_roster, "expected_revision": 4},
        )
        updated = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://testserver"},
            json={"roster": updated_roster, "expected_revision": 4},
        )

    assert callback_response.status_code == 303
    assert page.status_code == 200
    assert "Agent roster" in page.text
    assert "metadata only" in page.text
    assert current.status_code == 200
    assert current.json()["can_edit"] is True
    assert current.json()["revision"] == 4
    assert current.json()["roster"] == current_roster
    assert set(current.json()["roster"]["assignments"]) == {
        "context",
        "planning",
        "risk",
        "implementation",
        "repair",
    }
    assert cross_origin.status_code == 403
    assert updated.status_code == 200
    assert updated.json()["can_edit"] is True
    assert updated.json()["revision"] == 5
    assert updated.json()["updated_by"] == "verified-owner"
    assert [request.method for request in requests] == ["GET", "PUT"]
    assert "portal-internal-service-token" not in current.text + updated.text


def test_active_member_cannot_update_agent_roster(tmp_path):
    app = _create_app(tmp_path)
    forwarded = []
    roster = _roster_payload()

    def langgraph_response(request):
        forwarded.append(request)
        return httpx.Response(
            200,
            json={
                "roster": roster,
                "available_instances": ["gpu"],
                "revision": 1,
                "updated_at": None,
                "updated_by": None,
            },
        )

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        current = client.get("/api/agent-roster")
        update = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://testserver"},
            json={"roster": roster, "expected_revision": 1},
        )

    assert callback_response.status_code == 303
    assert current.status_code == 200
    assert current.json()["can_edit"] is False
    assert update.status_code == 403
    assert [request.method for request in forwarded] == ["GET"]


def test_agent_roster_maps_validation_conflict_and_service_errors(tmp_path):
    app = _create_app(tmp_path)
    requests = []

    def langgraph_response(request):
        requests.append(request)
        if request.method == "PUT" and len(requests) == 1:
            return httpx.Response(409, json={"detail": "private conflict detail"})
        if request.method == "PUT":
            return httpx.Response(422, json={"detail": "private validation detail"})
        return httpx.Response(503, json={"detail": "private service detail"})

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login_as_owner(client, app)
        roster = _roster_payload()
        invalid_roster = _roster_payload()
        invalid_roster["agents"][0]["tool_profile"] = "shell"
        invalid = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://testserver"},
            json={"roster": invalid_roster, "expected_revision": 0},
        )
        conflict = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://testserver"},
            json={"roster": roster, "expected_revision": 0},
        )
        rejected = client.put(
            "/api/agent-roster",
            headers={"Origin": "https://testserver"},
            json={"roster": roster, "expected_revision": 0},
        )
        unavailable = client.get("/api/agent-roster")

    assert invalid.status_code == 422
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "agent roster changed; reload before saving"
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == (
        "roster validation failed; verify profile and instance assignments"
    )
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"] == "workflow service unavailable"
    assert "private" not in conflict.text + rejected.text + unavailable.text
    assert len(requests) == 3


def test_active_member_cannot_save_agent_config(tmp_path):
    app = _create_app(tmp_path)
    forwarded = []
    app.state.langgraph_http_transport = httpx.MockTransport(
        lambda request: (
            forwarded.append(request)
            or httpx.Response(
                200,
                json={
                    "config": {
                        "completion_timeout_seconds": 45,
                    },
                    "version": 0,
                    "updated_at": None,
                    "updated_by": None,
                },
            )
        )
    )

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        config = client.get("/api/agent-config")
        update = client.put(
            "/api/agent-config",
            headers={"Origin": "https://testserver"},
            json={
                "completion_timeout_seconds": 60,
            },
        )

    assert callback_response.status_code == 303
    assert config.status_code == 200
    assert config.json()["can_edit"] is False
    assert update.status_code == 403
    assert [request.method for request in forwarded] == ["GET"]


def test_unverifiable_github_owner_role_fails_closed(tmp_path):
    app = _create_app(tmp_path)

    def failed_role_lookup(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        return _oauth_response(request)

    app.state.oauth_http_transport = httpx.MockTransport(failed_role_lookup)
    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)

    assert callback_response.status_code == 502
    assert not any(
        value.startswith("codefactory_dashboard_session=")
        for value in callback_response.headers.get_list("set-cookie")
    )


def test_local_preview_serves_live_data_without_auth_and_blocks_writes():
    settings = PortalSettings(
        internal_service_token="portal-preview-service-token",
        github_service_url="http://github-service",
        langgraph_service_url="http://langgraph-service",
    )
    app = create_preview_app(settings)
    github_requests = []
    langgraph_requests = []

    def github_response(request):
        github_requests.append(request)
        return httpx.Response(
            200,
            json={"workflows": [_workflow_summary(status="processing")]},
        )

    def langgraph_response(request):
        langgraph_requests.append(request)
        if request.url.path.endswith("/inference-models"):
            return httpx.Response(200, json={"models": ["live-model.gguf"]})
        if request.url.path.endswith("/agent-config"):
            return httpx.Response(
                200,
                json={
                    "config": {
                        "completion_timeout_seconds": 45,
                    },
                    "version": 2,
                    "updated_at": None,
                    "updated_by": None,
                },
            )
        if request.url.path.endswith("/agent-roster"):
            return httpx.Response(
                200,
                json={
                    "roster": _roster_payload(),
                    "available_instances": ["gpu", "cpu"],
                    "revision": 3,
                    "updated_at": None,
                    "updated_by": "preview-owner",
                },
            )
        if request.url.path.endswith("/executions"):
            return httpx.Response(
                200,
                json={
                    "executions": [
                        {
                            "thread_id": "live-task",
                            "checkpoint_id": "checkpoint-2",
                            "created_at": "2026-11-02T12:05:00Z",
                            "step": 2,
                            "workflow_status": "running",
                            "waiting_for": None,
                            "task_status": "running",
                            "event_type": "projects_v2_item",
                            "event_status": "processing",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "thread_id": "live-task",
                "checkpoints": [
                    {
                        "thread_id": "live-task",
                        "checkpoint_id": "checkpoint-2",
                        "created_at": "2026-11-02T12:05:00Z",
                        "step": 2,
                        "workflow_status": "running",
                        "waiting_for": None,
                        "task_status": "running",
                        "event_type": "projects_v2_item",
                        "event_status": "processing",
                    }
                ],
            },
        )

    app.state.github_http_transport = httpx.MockTransport(github_response)
    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)

    with TestClient(app) as client:
        dashboard = client.get("/")
        settings_page = client.get("/settings")
        stylesheet = client.get("/management-portal/assets/portal.css")
        script = client.get("/management-portal/assets/portal.js")
        settings_script = client.get("/management-portal/assets/settings.js")
        workflows = client.get("/api/workflows")
        config = client.get("/api/agent-config")
        models = client.get("/api/inference-models")
        roster = client.get("/api/agent-roster")
        executions = client.get("/api/executions")
        detail = client.get("/api/executions/live-task")
        updated = client.put(
            "/api/agent-config",
            json={
                "completion_timeout_seconds": 60,
            },
        )
        updated_roster = client.put(
            "/api/agent-roster",
            json={"roster": _roster_payload(), "expected_revision": 3},
        )

    assert dashboard.status_code == 200
    assert "Codefactory workflow state" in dashboard.text
    assert settings_page.status_code == 200
    assert "agent-config-form" in settings_page.text
    assert stylesheet.status_code == script.status_code == 200
    assert settings_script.status_code == 200
    assert "/api/agent-config" in settings_script.text
    assert "Local preview; live backend data is read-only." in settings_script.text
    assert workflows.json()["workflows"][0]["task_id"] == "PVTI_safe-task-id"
    assert workflows.json()["workflows"][0]["status"] == "processing"
    assert config.json()["preview"] is True
    assert config.json()["can_edit"] is False
    assert config.json()["version"] == 2
    assert models.json() == {"models": ["live-model.gguf"], "preview": True}
    assert roster.status_code == 200
    assert roster.json()["revision"] == 3
    assert roster.json()["can_edit"] is False
    assert roster.json()["preview"] is True
    assert executions.json()["executions"][0]["workflow_status"] == "running"
    assert detail.json()["thread_id"] == "live-task"
    assert updated.status_code == 403
    assert updated_roster.status_code == 403
    assert [request.method for request in github_requests] == ["GET"]
    assert [request.method for request in langgraph_requests] == ["GET"] * 5
    assert all(
        request.headers["Authorization"] == "Bearer portal-preview-service-token"
        for request in github_requests + langgraph_requests
    )


def test_local_preview_revalidates_dashboard_and_review_link_bundle():
    app = create_preview_app(PortalSettings())

    with TestClient(app) as client:
        dashboard = client.get("/")
        inference_page = client.get("/inference")
        script = client.get("/management-portal/assets/portal.js")

    assert dashboard.status_code == 200
    assert inference_page.status_code == 200
    assert "Loading model catalog..." in inference_page.text
    assert inference_page.headers["cache-control"] == "no-cache"
    assert script.status_code == 200
    assert dashboard.headers["cache-control"] == "no-cache"
    assert script.headers["cache-control"] == "no-cache"
    assert (
        "appendReviewLink(executionStatus, workflowsByTaskId.get(execution.thread_id))"
        in script.text
    )
    assert "reviewLink.textContent = 'Review feedback'" in script.text
    assert "reviewLink.href = reviewUrl" in script.text


def test_local_preview_fails_closed_without_internal_service_token():
    app = create_preview_app(PortalSettings())
    with TestClient(app) as client:
        workflows = client.get("/api/workflows")
    assert workflows.status_code == 503


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "testclient"])
def test_local_preview_allows_loopback_clients(host):
    assert _is_loopback_client(host)


@pytest.mark.parametrize("host", [None, "192.0.2.10", "localhost"])
def test_local_preview_rejects_non_loopback_clients(host):
    assert not _is_loopback_client(host)


@pytest.mark.parametrize("role", [None, "sensitive-role-marker", 1, [], {}])
def test_invalid_organization_role_logs_fixed_reason_without_response_data(
    tmp_path, caplog, role
):
    app = _create_app(tmp_path)

    def failed_owner_lookup(request):
        if request.url.path == f"/user/memberships/orgs/{GITHUB_ORGANIZATION}":
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "role": role,
                    "organization": {"login": GITHUB_ORGANIZATION},
                },
            )
        return _oauth_response(request)

    app.state.oauth_http_transport = httpx.MockTransport(failed_owner_lookup)
    caplog.set_level(logging.WARNING, logger="management_portal.auth")

    with TestClient(app, base_url="https://testserver") as client:
        login_response, callback_response = _login(client)

    state = parse_qs(urlsplit(login_response.headers["location"]).query)["state"][0]
    assert callback_response.status_code == 502
    assert "temporarily unavailable" in callback_response.text
    assert "phase=organization_membership_check" in caplog.text
    assert "exception_class=OrganizationRoleLookupError" in caplog.text
    assert "upstream_status=200" in caplog.text
    assert "reason_code=organization_role_shape_invalid" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    for sensitive_value in (
        "sensitive-role-marker",
        OAUTH_CLIENT_SECRET,
        OAUTH_ACCESS_TOKEN,
        "authorization-code",
        state,
        GITHUB_ORGANIZATION,
        GITHUB_OAUTH_CALLBACK_URL,
        "https://github.com",
    ):
        assert sensitive_value not in caplog.text
        assert sensitive_value not in callback_response.text


@pytest.mark.parametrize(
    ("failure_path", "phase"),
    [
        ("/login/oauth/access_token", "token_exchange"),
        (
            f"/user/memberships/orgs/{GITHUB_ORGANIZATION}",
            "organization_membership_check",
        ),
        ("/user", "user_lookup"),
    ],
)
def test_oauth_phase_failures_log_only_allowlisted_diagnostics(
    tmp_path, caplog, failure_path, phase
):
    app = _create_app(tmp_path)
    sensitive_error = "sensitive-upstream-error-marker"

    def failed_phase_response(request):
        if request.url.path == failure_path:
            return httpx.Response(502, text=sensitive_error)
        return _oauth_response(request)

    app.state.oauth_http_transport = httpx.MockTransport(failed_phase_response)
    caplog.set_level(logging.WARNING, logger="management_portal.auth")

    with TestClient(app, base_url="https://testserver") as client:
        login_response, callback_response = _login(client)

    state = parse_qs(urlsplit(login_response.headers["location"]).query)["state"][0]
    assert callback_response.status_code == 502
    assert "temporarily unavailable" in callback_response.text
    assert phase in caplog.text
    assert "HTTPStatusError" in caplog.text
    assert "upstream_status=502" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    for sensitive_value in (
        OAUTH_CLIENT_SECRET,
        OAUTH_ACCESS_TOKEN,
        "authorization-code",
        state,
        sensitive_error,
        GITHUB_OAUTH_CALLBACK_URL,
    ):
        assert sensitive_value not in caplog.text
        assert sensitive_value not in callback_response.text


def test_dashboard_auth_fails_closed_without_oauth_configuration(tmp_path):
    app = _create_app(tmp_path, oauth=False)

    with TestClient(app) as client:
        dashboard = client.get("/")
        api = client.get("/api/workflows")
        login = client.get("/auth/login")

    assert dashboard.status_code == api.status_code == login.status_code == 503
    assert dashboard.json()["detail"] == "Dashboard authentication is not configured"


def test_oauth_state_is_required_and_callback_query_is_redacted(tmp_path):
    app = _create_app(tmp_path)
    callback_query_strings = []

    @app.middleware("http")
    async def capture_callback_query_string(request, call_next):
        response = await call_next(request)
        if request.url.path == "/auth":
            callback_query_strings.append(request.scope["query_string"])
        return response

    with TestClient(app, base_url="https://testserver") as client:
        login_response = client.get("/auth/login", follow_redirects=False)
        invalid_callback = client.get(
            "/auth",
            params={"code": "sensitive-auth-code", "state": "incorrect-state"},
        )

    assert invalid_callback.status_code == 400
    assert "sensitive-auth-code" not in invalid_callback.text
    assert "incorrect-state" not in invalid_callback.text
    assert callback_query_strings == [b""]
    state_cookie = next(
        value
        for value in login_response.headers.get_list("set-cookie")
        if value.startswith(f"{DASHBOARD_STATE_COOKIE}_")
    )
    assert f"Max-Age={DASHBOARD_STATE_SECONDS}" in state_cookie
    assert "secure" in state_cookie.lower()
    assert "httponly" in state_cookie.lower()
    assert "samesite=lax" in state_cookie.lower()


def test_oauth_state_supports_multiple_in_flight_login_attempts(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        first_login = client.get("/auth/login", follow_redirects=False)
        first_state = parse_qs(urlsplit(first_login.headers["location"]).query)[
            "state"
        ][0]
        second_login = client.get("/auth/login", follow_redirects=False)
        second_state = parse_qs(urlsplit(second_login.headers["location"]).query)[
            "state"
        ][0]
        first_callback = client.get(
            "/auth",
            params={"code": "authorization-code", "state": first_state},
            follow_redirects=False,
        )
        second_callback = client.get(
            "/auth",
            params={"code": "authorization-code", "state": second_state},
            follow_redirects=False,
        )

    assert first_callback.status_code == second_callback.status_code == 303


def test_oauth_session_cookie_is_secure_http_only_and_short_lived(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)

    cookie = _set_cookie(callback_response, "codefactory_dashboard_session")
    assert callback_response.status_code == 303
    assert f"Max-Age={DASHBOARD_SESSION_SECONDS}" in cookie
    assert "path=/" in cookie.lower()
    assert "secure" in cookie.lower()
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()
    assert OAUTH_ACCESS_TOKEN not in cookie


def test_logout_clears_the_dashboard_session_cookie(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _, callback_response = _login(client)
        assert callback_response.status_code == 303
        logout_response = client.post("/auth/logout", follow_redirects=False)
        dashboard_response = client.get("/", follow_redirects=False)

    assert logout_response.status_code == 303
    cleared_cookie = _set_cookie(
        logout_response, "codefactory_dashboard_session"
    ).lower()
    assert "max-age=0" in cleared_cookie
    assert "secure" in cleared_cookie
    assert "httponly" in cleared_cookie
    assert dashboard_response.status_code == 303


def test_inactive_or_incorrect_organization_membership_is_denied(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="management_portal.auth")
    for status_code, membership in (
        (200, {"state": "pending", "organization": {"login": GITHUB_ORGANIZATION}}),
        (200, {"state": "active", "organization": {"login": "OtherOrganization"}}),
        (404, {}),
    ):
        app = _create_app(tmp_path)

        def response_for_membership(request):
            if request.url == "https://github.com/login/oauth/access_token":
                return httpx.Response(
                    200,
                    json={"access_token": OAUTH_ACCESS_TOKEN, "scope": "read:org"},
                )
            if request.url.path.endswith(
                f"/user/memberships/orgs/{GITHUB_ORGANIZATION}"
            ):
                return httpx.Response(status_code, json=membership)
            return httpx.Response(200, json={"login": "unapproved-member"})

        app.state.oauth_http_transport = httpx.MockTransport(response_for_membership)
        caplog.clear()
        with TestClient(app, base_url="https://testserver") as client:
            login_response, callback_response = _login(client)

        state = parse_qs(urlsplit(login_response.headers["location"]).query)["state"][0]
        assert callback_response.status_code == 403
        assert OAUTH_ACCESS_TOKEN not in callback_response.text
        assert "phase=organization_membership_check" in caplog.text
        assert "exception_class=OrganizationMembershipDenied" in caplog.text
        assert f"upstream_status={status_code}" in caplog.text
        assert all(record.exc_info is None for record in caplog.records)
        for sensitive_value in (OAUTH_CLIENT_SECRET, OAUTH_ACCESS_TOKEN, state):
            assert sensitive_value not in caplog.text
        assert "authorization-code" not in caplog.text


def test_inference_instance_api_is_owner_only_and_forwards_scoped_updates(tmp_path):
    app = _create_app(tmp_path)
    forwarded = []

    def langgraph_response(request):
        forwarded.append(request)
        if request.url.path == "/internal/management/inference-capabilities":
            return httpx.Response(
                200, json={"gpu_count": 2, "memory_request_max_gib": 16}
            )
        if request.url.path == "/internal/management/inference-models":
            return httpx.Response(
                200,
                json={
                    "models": [
                        "qwen2.5-32b-instruct-q4_k_m.gguf",
                        "qwen2.5-0.5b-instruct-q4_k_m.gguf",
                        "second-gpu.gguf",
                        "new-gpu-model.gguf",
                    ]
                },
            )
        if request.method == "POST":
            assert request.url.path == "/internal/management/inference-instances"
            assert json.loads(request.content) == {
                "instance_id": "ab234567cd",
                "gpu_count": 1,
                "cpu_enabled": True,
                "model_filename": "new-gpu-model.gguf",
                "memory_request_gib": 8,
                "context_size": 8192,
                "threads": 3,
                "created_by": "verified-owner",
            }
            return httpx.Response(
                201,
                json={
                    "config": {
                        "instance_id": "ab234567cd",
                        "gpu_count": 1,
                        "cpu_enabled": True,
                        "model_filename": "new-gpu-model.gguf",
                        "memory_request_gib": 8,
                        "context_size": 8192,
                        "threads": 3,
                        "rollout_status": "not_requested",
                    },
                    "version": 1,
                    "updated_at": "2026-11-04T12:00:00+00:00",
                    "updated_by": "verified-owner",
                },
            )
        if request.method == "DELETE":
            assert (
                request.url.path
                == "/internal/management/inference-instances/cpu-secondary"
            )
            return httpx.Response(
                200,
                json={"deleted": True, "instance_id": "cpu-secondary"},
            )
        if request.url.path.endswith("/context"):
            assert json.loads(request.content) == {
                "context_size": 16384,
                "updated_by": "verified-owner",
            }
            return httpx.Response(
                200,
                json={
                    "config": {
                        "instance_id": "gpu-secondary",
                        "gpu_count": 2,
                        "cpu_enabled": True,
                        "model_filename": "second-gpu.gguf",
                        "memory_request_gib": 56,
                        "context_size": 16384,
                        "threads": 3,
                        "workload_status": "provisioning",
                        "rollout_status": "not_requested",
                    },
                    "version": 1,
                    "updated_at": "2026-11-04T12:00:00+00:00",
                    "updated_by": "verified-owner",
                },
            )
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "instances": [
                        {
                            "config": {
                                "instance_id": "gpu",
                                "gpu_count": 2,
                                "cpu_enabled": True,
                                "model_filename": "qwen2.5-32b-instruct-q4_k_m.gguf",
                                "memory_request_gib": 56,
                                "context_size": 16384,
                                "threads": 4,
                                "rollout_status": "pending",
                                "rollout_request_id": "00000000-0000-0000-0000-000000000001",
                                "rollout_error": None,
                            },
                            "version": 0,
                            "updated_at": None,
                            "updated_by": None,
                        },
                        {
                            "config": {
                                "instance_id": "cpu",
                                "gpu_count": 0,
                                "cpu_enabled": True,
                                "model_filename": "qwen2.5-0.5b-instruct-q4_k_m.gguf",
                                "memory_request_gib": 2,
                                "context_size": 1024,
                                "threads": 2,
                                "rollout_status": "not_requested",
                                "rollout_request_id": None,
                                "rollout_error": None,
                            },
                            "version": 0,
                            "updated_at": None,
                            "updated_by": None,
                        },
                        {
                            "config": {
                                "instance_id": "gpu-secondary",
                                "gpu_count": 2,
                                "cpu_enabled": True,
                                "model_filename": "second-gpu.gguf",
                                "memory_request_gib": 56,
                                "context_size": 8192,
                                "threads": 3,
                                "rollout_status": "not_requested",
                            },
                            "version": 0,
                            "updated_at": None,
                            "updated_by": None,
                        },
                        {
                            "config": {
                                "instance_id": "cpu-secondary",
                                "gpu_count": 0,
                                "cpu_enabled": True,
                                "model_filename": "second-cpu.gguf",
                                "memory_request_gib": 2,
                                "context_size": 2048,
                                "threads": 2,
                                "rollout_status": "not_requested",
                            },
                            "version": 0,
                            "updated_at": None,
                            "updated_by": None,
                        },
                    ]
                },
            )
        body = json.loads(request.content)
        assert body == {
            "instance_id": "gpu-secondary",
            "model_filename": "new-gpu-model.gguf",
            "updated_by": "verified-owner",
        }
        return httpx.Response(
            200,
            json={
                "config": {
                    "instance_id": "gpu-secondary",
                    "gpu_count": 2,
                    "cpu_enabled": True,
                    "model_filename": "new-gpu-model.gguf",
                    "memory_request_gib": 56,
                    "context_size": 8192,
                    "threads": 3,
                    "rollout_status": "not_requested",
                },
                "version": 1,
                "updated_at": "2026-11-04T12:00:00+00:00",
                "updated_by": "verified-owner",
            },
        )

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        member_models = client.get("/api/inference-models")
        member_capabilities = client.get("/api/inference-capabilities")
        member_create = client.post(
            "/api/inference-instances",
            headers={"Origin": "https://testserver"},
            json={
                "instance_id": "ab234567cd",
                "gpu_count": 1,
                "cpu_enabled": True,
                "model_filename": "new-gpu-model.gguf",
                "memory_request_gib": 8,
                "context_size": 8192,
                "threads": 3,
            },
        )
        _login_as_owner(client, app)
        instances = client.get("/api/inference-instances")
        capabilities = client.get("/api/inference-capabilities")
        available_models = client.get("/api/inference-models")
        updated = client.put(
            "/api/inference-instances/gpu-secondary",
            headers={"Origin": "https://testserver"},
            json={"model_filename": "new-gpu-model.gguf"},
        )
        updated_context = client.put(
            "/api/inference-instances/gpu-secondary/context",
            headers={"Origin": "https://testserver"},
            json={"context_size": 16384},
        )
        invalid_context = client.put(
            "/api/inference-instances/gpu-secondary/context",
            headers={"Origin": "https://testserver"},
            json={"context_size": 511},
        )
        unavailable_update = client.put(
            "/api/inference-instances/gpu-secondary",
            headers={"Origin": "https://testserver"},
            json={"model_filename": "not-present.gguf"},
        )
        created = client.post(
            "/api/inference-instances",
            headers={"Origin": "https://testserver"},
            json={
                "instance_id": "ab234567cd",
                "gpu_count": 1,
                "cpu_enabled": True,
                "model_filename": "new-gpu-model.gguf",
                "memory_request_gib": 8,
                "context_size": 8192,
                "threads": 3,
            },
        )
        invalid_create = client.post(
            "/api/inference-instances",
            headers={"Origin": "https://testserver"},
            json={
                "instance_id": "ab234567cd",
                "gpu_count": 1,
                "cpu_enabled": True,
                "model_filename": "not-present.gguf",
                "memory_request_gib": 8,
                "context_size": 8192,
                "threads": 3,
            },
        )
        invalid_cpu_options = client.post(
            "/api/inference-instances",
            headers={"Origin": "https://testserver"},
            json={
                "instance_id": "ef234567ab",
                "gpu_count": 1,
                "cpu_enabled": False,
                "model_filename": "new-gpu-model.gguf",
                "memory_request_gib": 8,
                "context_size": 8192,
                "threads": 2,
            },
        )
        wrong_origin_delete = client.delete(
            "/api/inference-instances/cpu-secondary",
            headers={"Origin": "https://attacker.test"},
        )
        deleted = client.delete(
            "/api/inference-instances/cpu-secondary",
            headers={"Origin": "https://testserver"},
        )

    assert member_models.status_code == 403
    assert member_create.status_code == 403
    assert member_capabilities.status_code == 403
    assert capabilities.status_code == 200, capabilities.text
    assert (
        instances.status_code
        == available_models.status_code
        == updated.status_code
        == updated_context.status_code
        == 200
    )
    assert available_models.json()["models"][-1] == "new-gpu-model.gguf"
    assert "second-cpu.gguf" in [
        item["config"]["model_filename"] for item in instances.json()["instances"]
    ]
    assert "second-cpu.gguf" not in available_models.json()["models"]
    assert instances.json()["can_edit"] is True
    assert capabilities.json() == {"gpu_count": 2, "memory_request_max_gib": 16}
    assert "download_status" not in instances.json()["instances"][0]["config"]
    assert instances.json()["instances"][0]["config"]["rollout_status"] == "pending"
    assert instances.json()["instances"][0]["config"]["rollout_request_id"] == (
        "00000000-0000-0000-0000-000000000001"
    )
    assert [
        item["config"]["model_filename"] for item in instances.json()["instances"]
    ] == [
        "qwen2.5-32b-instruct-q4_k_m.gguf",
        "qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "second-gpu.gguf",
        "second-cpu.gguf",
    ]
    assert updated.json()["config"]["model_filename"] == "new-gpu-model.gguf"
    assert updated_context.json()["config"]["context_size"] == 16384
    assert updated_context.json()["config"]["workload_status"] == "provisioning"
    assert invalid_context.status_code == 422
    assert unavailable_update.status_code == 422
    assert created.status_code == 200
    assert created.json()["config"]["instance_id"] == "ab234567cd"
    assert created.json()["config"]["gpu_count"] == 1
    assert created.json()["config"]["cpu_enabled"] is True
    assert invalid_create.status_code == 422
    assert invalid_cpu_options.status_code == 422
    assert wrong_origin_delete.status_code == 403
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "instance_id": "cpu-secondary"}
    assert [request.method for request in forwarded] == [
        "GET",
        "GET",
        "GET",
        "GET",
        "PUT",
        "PUT",
        "GET",
        "GET",
        "POST",
        "GET",
        "DELETE",
    ]
    assert [request.url.path for request in forwarded] == [
        "/internal/management/inference-instances",
        "/internal/management/inference-capabilities",
        "/internal/management/inference-models",
        "/internal/management/inference-models",
        "/internal/management/inference-instances/gpu-secondary",
        "/internal/management/inference-instances/gpu-secondary/context",
        "/internal/management/inference-models",
        "/internal/management/inference-models",
        "/internal/management/inference-instances",
        "/internal/management/inference-models",
        "/internal/management/inference-instances/cpu-secondary",
    ]


def test_inference_instance_api_accepts_empty_instance_list_for_owner(tmp_path):
    app = _create_app(tmp_path)

    def langgraph_response(request):
        if request.url.path == "/internal/management/inference-instances":
            return httpx.Response(200, json={"instances": []})
        if request.url.path == "/internal/management/inference-models":
            return httpx.Response(200, json={"models": ["model.gguf"]})
        return httpx.Response(404)

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login_as_owner(client, app)
        response = client.get("/api/inference-instances")

    assert response.status_code == 200
    assert response.json() == {"instances": [], "can_edit": True}


def test_model_download_and_metrics_routes_enforce_owner_and_project_status(tmp_path):
    app = _create_app(tmp_path)
    forwarded = []
    request_id = "00000000-0000-0000-0000-000000000001"

    def langgraph_response(request):
        forwarded.append(request)
        if request.method == "POST":
            assert request.url.path == "/internal/management/inference-model-downloads"
            payload = json.loads(request.content)
            if "token=" in payload["model_url"]:
                return httpx.Response(422, json={"detail": "request rejected"})
            assert payload == {
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B-GGUF"
                "?show_file_info=Ornith-1.5-35B-Q4_K_M.gguf",
                "requested_by": "verified-owner",
            }
            return httpx.Response(
                202,
                json={
                    "request_id": request_id,
                    "model_filename": "model.gguf",
                    "requested_by": "verified-owner",
                    "status": "queued",
                    "public_error": None,
                    "attempts": 0,
                    "created_at": "2026-11-04T12:00:00+00:00",
                    "updated_at": "2026-11-04T12:00:00+00:00",
                },
            )
        if request.url.path.endswith("/active"):
            assert request.url.params["requested_by"] == "verified-owner"
            return httpx.Response(
                200,
                json={
                    "request": {
                        "request_id": request_id,
                        "model_filename": "model.gguf",
                        "requested_by": "verified-owner",
                        "status": "downloading",
                        "public_error": None,
                        "attempts": 1,
                        "created_at": "2026-11-04T12:00:00+00:00",
                        "updated_at": "2026-11-04T12:01:00+00:00",
                    }
                },
            )
        if request.url.path.endswith("/latest-failed"):
            assert request.url.params["requested_by"] == "verified-owner"
            return httpx.Response(
                200,
                json={
                    "request": {
                        "request_id": request_id,
                        "model_filename": "model.gguf",
                        "requested_by": "verified-owner",
                        "status": "failed",
                        "public_error": "Model download stopped after 5 worker attempts; check worker health and submit a new request to retry.",
                        "attempts": 5,
                        "created_at": "2026-11-04T12:00:00+00:00",
                        "updated_at": "2026-11-04T12:01:00+00:00",
                    }
                },
            )
        if request.url.path.endswith(request_id):
            assert request.url.params["requested_by"] == "verified-owner"
            return httpx.Response(
                200,
                json={
                    "request_id": request_id,
                    "model_filename": "model.gguf",
                    "requested_by": "verified-owner",
                    "status": "failed",
                    "public_error": "Model artifact SHA-256 did not match.",
                    "attempts": 1,
                    "created_at": "2026-11-04T12:00:00+00:00",
                    "updated_at": "2026-11-04T12:01:00+00:00",
                },
            )
        if request.url.path.startswith(
            "/internal/management/inference-model-downloads/"
        ):
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(
            200,
            json={
                "instances": [
                    {
                        "instance_id": instance,
                        "ram_used_bytes": {"value": None, "status": "unavailable"},
                        "vram_used_bytes": {"value": None, "status": "unavailable"},
                        "vram_total_bytes": {"value": None, "status": "unavailable"},
                    }
                    for instance in ("gpu", "cpu", "gpu-secondary", "cpu-secondary")
                ]
            },
        )

    app.state.langgraph_http_transport = httpx.MockTransport(langgraph_response)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        member_read = client.get("/api/inference-instances")
        member_submit = client.post(
            "/api/inference-model-downloads",
            headers={"Origin": "https://testserver"},
            json={
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B-GGUF"
                "?show_file_info=Ornith-1.5-35B-Q4_K_M.gguf",
            },
        )
        member_status = client.get(f"/api/inference-model-downloads/{request_id}")
        member_active = client.get("/api/inference-model-downloads/active")
        _login_as_owner(client, app)
        submitted = client.post(
            "/api/inference-model-downloads",
            headers={"Origin": "https://testserver"},
            json={
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/ornith-ai/Ornith-1.5-35B-A3B-GGUF"
                "?show_file_info=Ornith-1.5-35B-Q4_K_M.gguf",
            },
        )
        malformed = client.post(
            "/api/inference-model-downloads",
            headers={"Origin": "https://testserver"},
            json={
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/model?token=credential-marker",
            },
        )
        legacy_route = client.post(
            "/api/inference-instances/gpu/model-downloads",
            headers={"Origin": "https://testserver"},
            json={
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/org/repo/model.gguf",
            },
        )
        status = client.get(f"/api/inference-model-downloads/{request_id}")
        active_status = client.get("/api/inference-model-downloads/active")
        latest_failed_status = client.get(
            "/api/inference-model-downloads/latest-failed"
        )
        settings_script = client.get("/management-portal/assets/settings.js")
        foreign_status = client.get(
            "/api/inference-model-downloads/00000000-0000-0000-0000-000000000002"
        )
        metrics = client.get("/api/inference-metrics")

    assert (
        member_read.status_code
        == member_submit.status_code
        == member_status.status_code
        == member_active.status_code
        == 403
    )
    assert (
        submitted.status_code
        == status.status_code
        == active_status.status_code
        == latest_failed_status.status_code
        == metrics.status_code
        == 200
    )
    assert foreign_status.status_code == 404
    assert malformed.status_code == 422
    assert legacy_route.status_code == 404
    assert "credential-marker" not in malformed.text
    assert submitted.json()["status"] == "queued"
    assert "instance_id" not in submitted.json()
    assert status.json()["public_error"] == "Model artifact SHA-256 did not match."
    assert active_status.json()["request"]["status"] == "downloading"
    assert active_status.json()["request"]["model_filename"] == "model.gguf"
    assert active_status.json()["request"]["requested_by"] == "verified-owner"
    assert latest_failed_status.json()["request"]["status"] == "failed"
    assert latest_failed_status.json()["request"]["attempts"] == 5
    restore_handler = settings_script.text.split(
        "async function restoreActiveModelDownload()", 1
    )[1].split("async function requestInferenceModelDownload", 1)[0]
    assert restore_handler.index("/api/inference-model-downloads/active") < (
        restore_handler.index("/api/inference-model-downloads/latest-failed")
    )
    assert "model_url" not in active_status.json()["request"]
    assert [item["instance_id"] for item in metrics.json()["instances"]] == [
        "gpu",
        "cpu",
        "gpu-secondary",
        "cpu-secondary",
    ]
    assert [request.method for request in forwarded] == [
        "POST",
        "POST",
        "GET",
        "GET",
        "GET",
        "GET",
        "GET",
    ]


def test_inference_create_form_layout_and_internal_instance_id_generation(tmp_path):
    app = _create_app(tmp_path)

    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        inference_page = client.get("/inference")
        settings_script = client.get("/management-portal/assets/settings.js")
        stylesheet = client.get("/management-portal/assets/portal.css")

    assert inference_page.status_code == settings_script.status_code == 200
    assert stylesheet.status_code == 200
    assert inference_page.text.index('id="inference-instance-create-form"') < (
        inference_page.text.index('id="model-download-form"')
    )
    assert inference_page.text.index(">Create</button>") < inference_page.text.index(
        ">Download</button>"
    )
    stylesheet_text = stylesheet.text
    instance_card = inference_page.text.split(
        '<template id="inference-instance-template">', 1
    )[1].split("</template>", 1)[0]
    assert 'class="workload-status"' not in instance_card
    assert 'class="rollout-status"' not in instance_card
    title_row = instance_card.split('class="inference-instance-title-row"', 1)[1].split(
        "</div>", 1
    )[0]
    assert title_row.index("<h3>") < title_row.index(
        'class="delete-inference-instance"'
    )
    assert 'aria-label="Context size application details"' in instance_card
    assert "context-size-help" in instance_card
    assert "context-size-status audit-line" in instance_card
    assert "Saved context:" not in instance_card
    model_controls = stylesheet_text.split(
        ".inference-model-config .config-controls {", 1
    )[1].split("}", 1)[0]
    assert "flex-direction: row;" in model_controls
    assert "flex-wrap: nowrap;" in model_controls
    context_controls = stylesheet_text.split(
        ".inference-context-config .config-controls {", 1
    )[1].split("}", 1)[0]
    assert "flex-wrap: nowrap;" in context_controls
    assert ".inference-instance .config-controls button" in stylesheet_text
    create_form = inference_page.text.split(
        '<form id="inference-instance-create-form"', 1
    )[1].split("</form>", 1)[0]
    first_row = create_form.split('class="inference-create-settings"', 1)[1].split(
        'class="inference-create-actions"', 1
    )[0]
    first_row = " ".join(first_row.split())
    assert '<label for="new-inference-memory-request">RAM (GiB)</label>' in first_row
    assert (
        'id="new-inference-threads-help" class="field-tooltip" role="tooltip"'
        in first_row
    )
    assert (
        'id="new-inference-memory-request-help" class="field-tooltip" role="tooltip"'
        in first_row
    )
    assert 'aria-label="CPU thread allocation details"' in first_row
    assert 'aria-label="RAM allocation details"' in first_row
    assert "Each requested thread adds one CPU" in first_row
    assert "GPU-only uses the profile" in first_row
    assert "no memory limit is set" in first_row
    create_settings = create_form.split('class="inference-create-settings"', 1)[
        1
    ].split('id="new-inference-create-status"', 1)[0]
    assert 'class="inference-create-actions"' in create_settings
    assert 'id="create-inference-instance"' in create_settings
    assert "new-inference-create-status" in create_form
    assert "inference-resource-availability" in create_form
    assert ".field-tooltip-container:hover .field-tooltip" in stylesheet_text
    assert ".field-tooltip-container:focus-within .field-tooltip" in stylesheet_text
    assert "max-width: calc(100vw - 120px)" in stylesheet_text
    assert (
        '<label for="new-inference-context-size">Context (tokens)</label>' in first_row
    )
    assert (
        first_row.index('for="new-inference-gpu-toggle"')
        < first_row.index('for="new-inference-threads"')
        < first_row.index('for="new-inference-memory-request"')
        < first_row.index('for="new-inference-model"')
        < first_row.index('for="new-inference-context-size"')
    )
    assert 'id="new-inference-cpu-enabled"' in first_row
    assert 'name="instance_id"' not in create_form
    assert 'id="new-inference-instance-id"' not in create_form
    assert "suggested independently" not in create_form

    script = settings_script.text
    metrics_renderer = script.split("function renderInferenceMetrics(instances)", 1)[
        1
    ].split("async function loadInferenceMetrics", 1)[0]
    assert "Workload failed:" in metrics_renderer
    assert "Model rollout failed:" in metrics_renderer
    assert "['provisioning', 'deleting'].includes(workloadStatus)" in metrics_renderer
    assert "['pending', 'rolling_out'].includes(rolloutStatus)" in metrics_renderer
    assert "inferenceInstanceForms.keys()" in metrics_renderer
    assert "metricsByInstance.keys()" in metrics_renderer
    assert "className = 'inference-status-indicator'" in metrics_renderer
    assert "statusSummary.title = statusText" in metrics_renderer
    assert "statusSummary.setAttribute('aria-label'" in metrics_renderer
    assert "statusDetail.textContent = statusText" in metrics_renderer
    assert "form.dataset.memoryRequestGiB" in script
    assert "form.dataset.threads" in script
    assert "form.dataset.cpuEnabled" in script
    instance_toggle = script.split(
        "function setInferenceInstanceToggle(button, instanceId, expanded)", 1
    )[1].split("function renderInferenceMetrics(instances)", 1)[0]
    assert "button.textContent = instanceId.toUpperCase()" in instance_toggle
    assert "details)" not in instance_toggle
    assert "hasGpu ? `RAM: ${ram} | VRAM: ${used} / ${total}`" in metrics_renderer
    assert "detailsCell.colSpan = 4" in metrics_renderer
    assert "toggle.type = 'button'" in metrics_renderer
    assert "toggle.setAttribute('aria-controls', detailsId)" in metrics_renderer
    assert (
        "setInferenceInstanceToggle(toggle, instanceId, expanded)" in metrics_renderer
    )
    assert "detailsRow.hidden = !expanded" in metrics_renderer
    assert "inferenceMetricsBody.append(row, detailsRow)" in metrics_renderer
    assert "expandedInstanceIds.has(instanceId)" in metrics_renderer
    for metric_field in (
        "ram_used_bytes",
        "vram_used_bytes",
        "vram_total_bytes",
    ):
        assert metric_field in metrics_renderer
    assert "cpu_utilization_percent" not in metrics_renderer
    assert "gpu_utilization_percent" not in metrics_renderer
    assert "sampled_at" not in metrics_renderer
    assert "window.setInterval(loadInferenceMetrics, 15000)" not in script
    assert "INFERENCE_METRICS_REFRESH_MS = 15000" in script
    assert "INFERENCE_DOWNLOAD_REFRESH_MS = 3000" in script
    assert "INFERENCE_POLL_MAX_BACKOFF_MS = 60000" in script
    assert "function handleInferenceVisibilityChange()" in script
    assert "if (document.hidden) return;" in script
    assert "downloadPollPromise" in script
    assert "inferenceMetricsLoadPromise" in script
    assert "inferenceInstancesLoadPromise" in script
    assert "requestVersion !== downloadStateVersion" in script
    assert "Context size unchanged." in script
    generator = script.split("function generateInferenceInstanceId()", 1)[1].split(
        "function updateInferenceComputeControls()", 1
    )[0]
    assert "crypto.getRandomValues(new Uint8Array(10))" in generator
    assert "'abcdefghijklmnopqrstuvwxyz234567'[byte & 31]" in generator
    assert "Object.hasOwn(savedInferenceModels, candidate)" in generator
    assert "return candidate;" in generator
    assert "newInferenceInstanceId" not in script
    assert "suggestInferenceInstanceId" not in script
    assert "function refreshSuggestedInferenceInstanceId()" not in script
    compute_controls = script.split("function updateInferenceComputeControls()", 1)[
        1
    ].split("function setGpuSelectionOpen", 1)[0]
    assert "updateInferenceCreateState();" in compute_controls

    create_handler = script.split("async function createInferenceInstance(event)", 1)[
        1
    ].split("async function deleteInferenceInstance", 1)[0]
    assert "gpu_count: gpuCount" in create_handler
    assert "cpu_enabled: newInferenceCpuEnabled.checked" in create_handler
    assert "const instanceId = generateInferenceInstanceId();" in create_handler
    assert "instance_id: instanceId" in create_handler
    assert "instance_id: newInferenceInstanceId.value" not in create_handler
    assert (
        "That generated instance ID was already in use. Retry to generate another."
        in create_handler
    )

    assert (
        "grid-template-columns: minmax(220px, 1.55fr) minmax(96px, 0.7fr) "
        "minmax(150px, 1.1fr) minmax(240px, 1.8fr) minmax(120px, 0.8fr) auto;"
        in stylesheet.text
    )
    assert "height: 38px;" in stylesheet.text
    assert "min-width: min(240px, 100%);" in stylesheet.text
    assert "@media (max-width: 600px)" in stylesheet.text
    assert "@media (min-width: 601px) and (max-width: 960px)" in stylesheet.text
    action_layout = stylesheet.text.split(".inference-create-actions {", 1)[1].split(
        ".gpu-selection {", 1
    )[0]
    assert "display: flex;" in action_layout
    assert "justify-self: end;" in action_layout
    mobile_layout = stylesheet.text.split("@media (max-width: 600px)", 1)[1].split(
        "@media (min-width: 601px)", 1
    )[0]
    assert ".inference-create-settings" in mobile_layout
    assert "grid-template-columns: minmax(0, 1fr);" in mobile_layout
    assert ".inference-create-identity" not in mobile_layout
    assert ".gpu-selection-panel[hidden]" in stylesheet.text
    title_layout = stylesheet.text.split(".inference-instance-title-row {", 1)[1].split(
        "}", 1
    )[0]
    assert "justify-content: space-between;" in title_layout
    assert ".inference-status-cell" in stylesheet.text
