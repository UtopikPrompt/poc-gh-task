import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

from jsonschema import Draft202012Validator


CODEFACTORY_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_ROOT = CODEFACTORY_ROOT / "contracts"


def test_event_contracts_are_valid_json_schemas():
    schema_paths = sorted((CONTRACTS_ROOT / "events").rglob("*.json"))
    assert schema_paths

    for schema_path in schema_paths:
        schema = json.loads(schema_path.read_text())
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        examples = schema.get("examples", [])
        assert examples, f"{schema_path} must define at least one example"
        for example in examples:
            validator.validate(example)


def test_openapi_contracts_have_valid_metadata_and_local_references():
    openapi_paths = sorted((CONTRACTS_ROOT / "openapi").glob("*.json"))
    assert openapi_paths

    for openapi_path in openapi_paths:
        document = json.loads(openapi_path.read_text())
        assert document["openapi"].startswith("3.1.")
        assert document["info"]["title"]
        assert document["info"]["version"]
        assert document["paths"]

        for reference in _references(document):
            parsed_reference = urlsplit(reference)
            if parsed_reference.scheme or parsed_reference.netloc:
                continue
            if not parsed_reference.path:
                continue

            target = openapi_path.parent / unquote(parsed_reference.path)
            assert target.is_file(), f"{openapi_path}: unresolved $ref {reference}"


def test_workflow_inspection_contract_is_authenticated_and_read_only():
    github_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "github-service.json").read_text()
    )
    operation = github_contract["paths"]["/internal/management/workflows"]["get"]
    assert operation["security"] == [{"bearerAuth": []}]
    assert not {
        "/api/workflows",
        "/api/workflows/{task_id}/retry",
        "/api/agent-config",
        "/api/executions",
        "/api/executions/{thread_id}",
        "/api/executions/{thread_id}/resolve-no-ci",
    } & set(github_contract["paths"])

    start_task = github_contract["paths"]["/internal/github/start-task"]["post"]
    assert start_task["security"] == [{"bearerAuth": []}]
    conflict = start_task["responses"]["409"]
    assert conflict["$ref"] == "#/components/responses/TaskStartConflict"
    conflict_contract = github_contract["components"]["responses"]["TaskStartConflict"]
    assert "CI_READINESS_NOT_CONFIGURED" in conflict_contract["description"]
    assert "CI_READINESS_UNKNOWN" in conflict_contract["description"]
    assert (
        "detail"
        in conflict_contract["content"]["application/json"]["schema"]["properties"]
    )
    conflict_schema = conflict_contract["content"]["application/json"]["schema"]
    conflict_validator = Draft202012Validator(conflict_schema)
    conflict_validator.validate(
        {"detail": "CI_READINESS_NOT_CONFIGURED: required checks are missing."}
    )
    conflict_validator.validate(
        {"detail": "CI_READINESS_UNKNOWN: Administration: read is unavailable."}
    )
    retry_task = github_contract["paths"][
        "/internal/management/workflows/{task_id}/retry"
    ]["post"]
    assert retry_task["security"] == [{"bearerAuth": []}]

    summary_schema = github_contract["components"]["schemas"]["WorkflowSummary"]
    Draft202012Validator.check_schema(summary_schema)
    Draft202012Validator(summary_schema).validate(
        {
            "task_id": "PVTI_item",
            "issue_number": None,
            "repository": "example/project",
            "pull_request_number": 47,
            "pull_request_id": "PR_node_id",
            "latest_event": "merged",
            "latest_event_at": "2026-11-02 12:00:00",
            "delivery_id": "delivery-3",
            "delivery_status": "accepted",
            "status": "queued",
            "attempts": 0,
            "has_failure": False,
            "ci_readiness_status": None,
            "ci_readiness_error": None,
            "pull_request_merged": True,
            "ci_status": "success",
            "ci_complete": True,
        }
    )
    Draft202012Validator(summary_schema).validate(
        {
            "task_id": "PVTI_no-ci",
            "issue_number": None,
            "repository": "example/project",
            "pull_request_number": 47,
            "pull_request_id": "PR_node_id",
            "latest_event": "ci",
            "latest_event_at": "2026-11-02 12:00:00",
            "delivery_id": "delivery-no-ci",
            "delivery_status": "accepted",
            "status": "processed",
            "attempts": 0,
            "has_failure": False,
            "ci_readiness_status": None,
            "ci_readiness_error": None,
            "pull_request_merged": None,
            "ci_status": "unavailable",
            "ci_complete": True,
        }
    )

    langgraph_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "langgraph-service.json").read_text()
    )
    description = langgraph_contract["info"]["description"].lower()
    assert "raw checkpoint blobs" in description
    assert "issue/source payloads" in description
    assert "no management api" not in description
    assert langgraph_contract["paths"]["/internal/management/agent-config"]["get"][
        "security"
    ] == [{"bearerAuth": []}]
    model_config_schema = langgraph_contract["components"]["schemas"]["AgentConfig"]
    assert set(model_config_schema["properties"]) == {"completion_timeout_seconds"}
    assert (
        "model_profile"
        not in langgraph_contract["components"]["schemas"]["AgentConfigUpdate"][
            "required"
        ]
    )
    assert "/internal/management/inference-instances" in langgraph_contract["paths"]
    assert langgraph_contract["paths"][
        "/internal/reconciler/inference-workloads/claim"
    ]["post"]["security"] == [{"reconcilerBearerAuth": []}]
    assert langgraph_contract["paths"][
        "/internal/reconciler/inference-workloads/{event_id}/ack"
    ]["post"]["security"] == [{"reconcilerBearerAuth": []}]
    assert langgraph_contract["paths"]["/internal/management/agent-roster"]["get"][
        "security"
    ] == [{"bearerAuth": []}]
    assert langgraph_contract["paths"]["/internal/management/agent-roster"]["put"][
        "responses"
    ]["409"]
    assert (
        "unavailable inference instance"
        in langgraph_contract["paths"]["/internal/management/agent-roster"]["put"][
            "responses"
        ]["422"]["description"]
    )
    roster_schema = langgraph_contract["components"]["schemas"]["AgentRoster"]
    Draft202012Validator.check_schema(roster_schema)
    assert roster_schema["properties"]["assignments"]["required"] == [
        "context",
        "planning",
        "risk",
        "implementation",
        "repair",
    ]
    assert "instance_assignments" in roster_schema["required"]
    assert "required" not in roster_schema["properties"]["instance_assignments"]
    roster_response = langgraph_contract["components"]["schemas"]["AgentRosterRecord"]
    assert "available_instances" in roster_response["required"]
    assert langgraph_contract["paths"]["/internal/management/executions"]["get"][
        "security"
    ] == [{"bearerAuth": []}]
    assert langgraph_contract["paths"][
        "/internal/management/executions/{thread_id}/resolve-no-ci"
    ]["post"]["security"] == [{"bearerAuth": []}]
    execution_schema = langgraph_contract["components"]["schemas"]["ExecutionSummary"]
    Draft202012Validator.check_schema(execution_schema)
    assert not {"issue", "context", "change", "checkpoint"} & set(
        execution_schema["properties"]
    )
    assert execution_schema["properties"]["next_nodes"]["type"] == "array"
    assert execution_schema["properties"]["next_nodes"]["maxItems"] == 16
    assert "no_ci_resolution" in execution_schema["properties"]

    portal_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "management-portal.json").read_text()
    )
    assert portal_contract["paths"]["/api/workflows"]["get"]["security"] == [
        {"portalSession": []}
    ]
    assert portal_contract["paths"]["/api/agent-config"]["put"]["security"] == [
        {"portalSession": []}
    ]
    assert portal_contract["paths"]["/api/agent-config"]["put"]["responses"]["403"]
    assert portal_contract["paths"]["/api/executions/{thread_id}/resolve-no-ci"][
        "post"
    ]["security"] == [{"portalSession": []}]
    assert portal_contract["paths"]["/api/workflows/{task_id}/retry"]["post"][
        "security"
    ] == [{"portalSession": []}]
    assert (
        "403"
        in portal_contract["paths"]["/api/workflows/{task_id}/retry"]["post"][
            "responses"
        ]
    )
    assert (
        portal_contract["components"]["securitySchemes"]["portalSession"]["name"]
        == "codefactory_dashboard_session"
    )
    config_schema = portal_contract["components"]["schemas"]["AgentConfig"]
    Draft202012Validator(config_schema).validate({"completion_timeout_seconds": 60})
    assert "/api/inference-instances" in portal_contract["paths"]
    portal_roster = portal_contract["paths"]["/api/agent-roster"]
    assert portal_roster["put"]["security"] == [{"portalSession": []}]
    assert "422" in portal_roster["put"]["responses"]
    portal_roster_schema = portal_contract["components"]["schemas"]["AgentRoster"]
    Draft202012Validator.check_schema(portal_roster_schema)
    assert "instance_assignments" in portal_roster_schema["required"]


def test_inference_download_and_metrics_contracts_are_registered_and_safe():
    langgraph_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "langgraph-service.json").read_text()
    )
    portal_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "management-portal.json").read_text()
    )
    internal_download = langgraph_contract["paths"][
        "/internal/management/inference-model-downloads"
    ]["post"]
    internal_status = langgraph_contract["paths"][
        "/internal/management/inference-model-downloads/{request_id}"
    ]["get"]
    portal_download = portal_contract["paths"]["/api/inference-model-downloads"]["post"]
    portal_status = portal_contract["paths"][
        "/api/inference-model-downloads/{request_id}"
    ]["get"]

    assert internal_download["security"] == [{"bearerAuth": []}]
    assert internal_status["security"] == [{"bearerAuth": []}]
    assert portal_download["security"] == [{"portalSession": []}]
    assert portal_status["security"] == [{"portalSession": []}]
    assert "403" in portal_download["responses"]
    assert "403" in portal_status["responses"]
    assert (
        "/internal/management/inference-instances/{instance_id}/model-downloads"
        not in langgraph_contract["paths"]
    )
    assert (
        "/api/inference-instances/{instance_id}/model-downloads"
        not in portal_contract["paths"]
    )
    assert (
        "instance_id"
        not in langgraph_contract["components"]["schemas"]["ModelDownloadRecord"][
            "properties"
        ]
    )
    assert (
        "instance_id"
        not in portal_contract["components"]["schemas"]["PortalModelDownloadRecord"][
            "properties"
        ]
    )
    for contract, schema_name in (
        (langgraph_contract, "InferenceInstanceRecord"),
        (portal_contract, "InferenceInstanceRecord"),
    ):
        instance_properties = contract["components"]["schemas"][schema_name][
            "properties"
        ]["config"]["properties"]
        assert not {
            "model_url",
            "model_sha256",
            "download_status",
            "download_request_id",
            "download_error",
        }.intersection(instance_properties)
        workload_status_schema = instance_properties["workload_status"]
        if "$ref" in workload_status_schema:
            assert workload_status_schema["$ref"].endswith("/InferenceWorkloadStatus")
        else:
            assert workload_status_schema["enum"] == [
                "provisioning",
                "ready",
                "deleting",
                "failed",
                "deleted",
            ]
        assert "workload_error" in instance_properties
    assert (
        "model_url"
        not in langgraph_contract["components"]["schemas"]["ModelDownloadRecord"][
            "properties"
        ]
    )
    assert (
        "model_sha256"
        not in langgraph_contract["components"]["schemas"]["ModelDownloadRecord"][
            "properties"
        ]
    )
    assert langgraph_contract["components"]["schemas"]["DownloadStatus"]["enum"] == [
        "queued",
        "downloading",
        "verifying",
        "ready",
        "failed",
    ]
    assert "/api/inference-metrics" in portal_contract["paths"]
    assert langgraph_contract["paths"][
        "/internal/management/inference-model-downloads/active"
    ]["get"]["security"] == [{"bearerAuth": []}]
    internal_download_status = langgraph_contract["paths"][
        "/internal/management/inference-model-downloads/{request_id}"
    ]["get"]
    assert any(
        parameter["name"] == "requested_by"
        and parameter["in"] == "query"
        and parameter["required"]
        for parameter in internal_download_status["parameters"]
    )
    assert portal_contract["paths"]["/api/inference-model-downloads/active"]["get"][
        "security"
    ] == [{"portalSession": []}]
    assert langgraph_contract["components"]["schemas"]["RolloutStatus"]["enum"] == [
        "not_requested",
        "pending",
        "rolling_out",
        "ready",
        "failed",
    ]
    workload_ack = langgraph_contract["components"]["schemas"][
        "InferenceWorkloadAcknowledgeResponse"
    ]
    assert workload_ack["properties"]["status"]["enum"] == [
        "succeeded",
        "retrying",
        "failed",
    ]
    for schema_name in (
        "ModelDownloadRequest",
        "InferenceMetrics",
        "InferenceCapabilities",
    ):
        Draft202012Validator.check_schema(
            langgraph_contract["components"]["schemas"][schema_name]
        )


def test_inference_instance_lifecycle_contracts_are_on_instance_paths():
    langgraph_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "langgraph-service.json").read_text()
    )
    portal_contract = json.loads(
        (CONTRACTS_ROOT / "openapi" / "management-portal.json").read_text()
    )

    internal_collection = langgraph_contract["paths"][
        "/internal/management/inference-instances"
    ]
    internal_item = langgraph_contract["paths"][
        "/internal/management/inference-instances/{instance_id}"
    ]
    internal_context = langgraph_contract["paths"][
        "/internal/management/inference-instances/{instance_id}/context"
    ]["put"]
    portal_collection = portal_contract["paths"]["/api/inference-instances"]
    portal_item = portal_contract["paths"]["/api/inference-instances/{instance_id}"]
    portal_context = portal_contract["paths"][
        "/api/inference-instances/{instance_id}/context"
    ]["put"]

    assert internal_collection["post"]["security"] == [{"bearerAuth": []}]
    assert internal_collection["post"]["responses"]["201"]
    internal_capabilities = langgraph_contract["paths"][
        "/internal/management/inference-capabilities"
    ]["get"]
    assert internal_capabilities["security"] == [{"bearerAuth": []}]
    assert internal_item["delete"]["security"] == [{"bearerAuth": []}]
    assert internal_context["security"] == [{"bearerAuth": []}]
    assert {"409", "422"} <= set(internal_context["responses"])
    assert portal_collection["post"]["security"] == [{"portalSession": []}]
    assert portal_item["delete"]["security"] == [{"portalSession": []}]
    assert portal_context["security"] == [{"portalSession": []}]
    assert {"403", "409", "422"} <= set(portal_context["responses"])
    for contract, schema_name in (
        (langgraph_contract, "InferenceInstanceContextUpdate"),
        (portal_contract, "InferenceInstanceContextPayload"),
    ):
        context_schema = contract["components"]["schemas"][schema_name]
        Draft202012Validator.check_schema(context_schema)
        assert context_schema["properties"]["context_size"]["minimum"] == 512
        assert context_schema["properties"]["context_size"]["maximum"] == 131072
    portal_capabilities = portal_contract["paths"]["/api/inference-capabilities"]["get"]
    assert portal_capabilities["security"] == [{"portalSession": []}]
    assert set(portal_contract["paths"]["/api/inference-models"]) == {"get"}
    assert "Deployment" in internal_collection["post"]["description"]
    portal_schemas = portal_contract["components"]["schemas"]
    portal_create = portal_schemas["InferenceInstanceCreatePayload"]
    assert {"gpu_count", "cpu_enabled"} <= set(portal_create["required"])
    assert "compute_type" not in portal_create["properties"]
    assert "threads" not in portal_create["required"]
    assert portal_create["properties"]["gpu_count"]["maximum"] == 32
    assert portal_create["properties"]["context_size"]["maximum"] == 131072
    assert portal_create["properties"]["instance_id"]["pattern"] == (r"^[a-z2-7]{10}$")
    portal_create_validator = Draft202012Validator(
        {
            "$ref": "#/components/schemas/InferenceInstanceCreatePayload",
            "components": portal_contract["components"],
        }
    )
    cpu_payload = {
        "instance_id": "ab234567cd",
        "gpu_count": 0,
        "cpu_enabled": True,
        "model_filename": "model.gguf",
        "memory_request_gib": 8,
        "context_size": 65536,
    }
    assert portal_create_validator.is_valid(cpu_payload)
    assert not portal_create_validator.is_valid({**cpu_payload, "context_size": 65537})
    gpu_payload = {**cpu_payload, "gpu_count": 1, "cpu_enabled": False}
    assert portal_create_validator.is_valid({**gpu_payload, "context_size": 131072})
    assert not portal_create_validator.is_valid({**gpu_payload, "context_size": 131073})
    hybrid_payload = {
        **cpu_payload,
        "gpu_count": 1,
        "threads": 3,
        "context_size": 131072,
    }
    assert portal_create_validator.is_valid(hybrid_payload)
    assert not portal_create_validator.is_valid(
        {**hybrid_payload, "context_size": 131073}
    )
    assert (
        "Kubernetes selects physical devices"
        in portal_collection["post"]["description"]
    )
    langgraph_schemas = langgraph_contract["components"]["schemas"]
    assert langgraph_schemas["RolloutStatus"]["enum"] == [
        "not_requested",
        "pending",
        "rolling_out",
        "ready",
        "failed",
    ]
    langgraph_create_validator = Draft202012Validator(
        {
            "$ref": "#/components/schemas/InferenceInstanceCreate",
            "components": langgraph_contract["components"],
        }
    )
    service_cpu_payload = {
        **cpu_payload,
        "created_by": "owner",
    }
    assert langgraph_create_validator.is_valid(service_cpu_payload)
    assert not langgraph_create_validator.is_valid(
        {**service_cpu_payload, "context_size": 65537}
    )
    assert langgraph_create_validator.is_valid(
        {
            **service_cpu_payload,
            "gpu_count": 1,
            "cpu_enabled": False,
            "context_size": 131072,
        }
    )
    assert langgraph_create_validator.is_valid(
        {**service_cpu_payload, "gpu_count": 1, "threads": 3, "context_size": 131072}
    )
    assert not langgraph_create_validator.is_valid(
        {**service_cpu_payload, "gpu_count": 1, "threads": 3, "context_size": 131073}
    )
    workload_event_validator = Draft202012Validator(
        {
            "$ref": "#/components/schemas/InferenceWorkloadEvent",
            "components": langgraph_contract["components"],
        }
    )
    cpu_event = {
        "event_id": "00000000-0000-0000-0000-000000000001",
        "instance_id": "cpu",
        "gpu_count": 0,
        "cpu_enabled": True,
        "operation": "ensure",
        "model_filename": "model.gguf",
        "memory_request_gib": 8,
        "context_size": 65536,
        "threads": 2,
        "lease_token": "00000000-0000-0000-0000-000000000002",
        "attempts": 1,
    }
    assert workload_event_validator.is_valid(cpu_event)
    assert not workload_event_validator.is_valid({**cpu_event, "context_size": 65537})
    assert langgraph_schemas["InferenceInstanceCreate"]["properties"]["instance_id"][
        "pattern"
    ] == (r"^[a-z2-7]{10}$")
    assert (
        langgraph_schemas["InferenceInstanceCreate"]["properties"]["context_size"][
            "maximum"
        ]
        == 131072
    )
    assert any(
        rule.get("then", {})
        .get("properties", {})
        .get("context_size", {})
        .get("maximum")
        == 65536
        for rule in portal_create["allOf"]
    )
    assert {"gpu_count", "cpu_enabled"} <= set(
        langgraph_schemas["InferenceInstanceCreate"]["required"]
    )
    assert {"gpu_count", "cpu_enabled"} <= set(
        langgraph_schemas["InferenceWorkloadEvent"]["required"]
    )
    assert (
        "compute_type" not in langgraph_schemas["InferenceInstanceCreate"]["properties"]
    )


def _references(value):
    if isinstance(value, dict):
        reference = value.get("$ref")
        if isinstance(reference, str):
            yield reference
        for child in value.values():
            yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)
