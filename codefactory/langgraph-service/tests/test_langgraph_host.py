import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
import sys
from types import ModuleType, SimpleNamespace
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
import pytest
from langgraph_service.storage import migrate
from langgraph_service.agent_config import AgentConfig
from langgraph_service.inference_config import InferenceInstanceConfig
from langgraph_service.storage.agent_roster_store import AgentRosterSnapshot
from langgraph_service.storage.config_store import AgentConfigSnapshot
from langgraph_service.storage.inference_config_store import InferenceInstanceSnapshot
from langgraph_service.storage.database import postgres_url_from_environment
from langgraph_service import host
from langgraph_service.workflow.operations import WorkflowOperations
from langgraph_service.workflow.service import LangGraphTaskService
from langgraph_service.workflow.workflow_operations import make_operations
from sqlalchemy.engine import make_url


def _configure(monkeypatch, module_name):
    for key, value in {
        "LANGGRAPH_DB_HOST": "postgres.example.test",
        "LANGGRAPH_DB_PORT": "5432",
        "LANGGRAPH_DB_NAME": "langgraph",
        "LANGGRAPH_DB_USERNAME": "langgraph-user",
        "LANGGRAPH_DB_PASSWORD": "langgraph-secret",
        "LANGGRAPH_DB_SSLMODE": "verify-full",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GITHUB_SERVICE_URL", "http://github-service:8000")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "service-token")
    monkeypatch.setenv("MODEL_RECONCILER_TOKEN", "rollout-token")
    monkeypatch.setenv("MODEL_ARTIFACT_API_URL", "http://model-artifacts.example.test")
    monkeypatch.setenv("WORKFLOW_OPERATIONS_MODULE", module_name)


def _roster_payload():
    roles = {
        "context": "gather_context",
        "planning": "create_plan",
        "risk": "assess_risk",
        "implementation": "prepare_changes",
        "repair": "repair_changes",
    }
    return {
        "agents": [
            {
                "agent_id": role,
                "name": f"{role} specialist",
                "description": f"Handles the {role} stage.",
                "prompt_content": f"Focus on {role} work.",
                "model_profile": "local_llama_cpp",
                "skill_ids": [],
                "tool_profile": tool,
            }
            for role, tool in roles.items()
        ],
        "assignments": {role: role for role in roles},
        "instance_assignments": {role: "cpu" for role in roles},
    }


def test_execution_instance_resolver_rechecks_readiness_and_fails_closed():
    class InferenceConfigStore:
        usable_instances = {"cpu": 2}

        def get_usable_instances(self):
            return self.usable_instances

    store = InferenceConfigStore()

    assert host._resolve_inference_instance_url(store, "cpu") == (
        "http://llama-cpp-server-cpu.inference.svc.cluster.local:8080"
    )
    store.usable_instances = {"gpu": 0}
    assert host._resolve_inference_instance_url(store, "gpu") == (
        "http://llama-cpp-server.inference.svc.cluster.local:8081"
    )
    store.usable_instances = {}
    with pytest.raises(
        ValueError, match="assigned inference instance 'cpu'.*unavailable"
    ):
        host._resolve_inference_instance_url(store, "cpu")


def test_langgraph_host_requires_separate_database_and_service_contract(monkeypatch):
    for suffix in ("HOST", "PORT", "NAME", "USERNAME", "PASSWORD", "SSLMODE"):
        monkeypatch.delenv(f"LANGGRAPH_DB_{suffix}", raising=False)
    monkeypatch.delenv("GITHUB_SERVICE_URL", raising=False)
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE", raising=False)

    with pytest.raises(ValueError, match="LANGGRAPH_DB_HOST"):
        host.create_app()


def test_langgraph_host_does_not_fallback_to_database_url(monkeypatch):
    monkeypatch.setenv("LANGGRAPH_DATABASE_URL", "postgresql://legacy/db")
    for suffix in ("HOST", "PORT", "NAME", "USERNAME", "PASSWORD", "SSLMODE"):
        monkeypatch.delenv(f"LANGGRAPH_DB_{suffix}", raising=False)
    monkeypatch.setenv("GITHUB_SERVICE_URL", "http://github-service:8000")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "service-token")
    monkeypatch.setenv("WORKFLOW_OPERATIONS_MODULE", "unused_worker_module")

    with pytest.raises(ValueError, match="LANGGRAPH_DB_HOST"):
        host.create_app()


def test_langgraph_host_requires_database_username(monkeypatch):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("LANGGRAPH_DB_USERNAME")

    with pytest.raises(ValueError, match="LANGGRAPH_DB_USERNAME"):
        host.create_app()


def test_langgraph_database_credentials_are_service_specific_and_structured(
    monkeypatch,
):
    _configure(monkeypatch, "unused_worker_module")

    parsed = make_url(postgres_url_from_environment("LANGGRAPH", required=True))

    assert parsed.username == "langgraph-user"
    assert parsed.password == "langgraph-secret"
    assert parsed.database == "langgraph"


def test_migration_admin_url_uses_structured_database_settings(monkeypatch):
    for key, value in {
        "POSTGRES_ADMIN_USERNAME": "codefactory_admin",
        "POSTGRES_ADMIN_PASSWORD": "admin:password/with?reserved",
        "GITHUB_DB_HOST": "codefactory-postgres",
        "GITHUB_DB_PORT": "5432",
        "GITHUB_DB_NAME": "codefactory",
        "GITHUB_DB_SSLMODE": "disable",
    }.items():
        monkeypatch.setenv(key, value)

    parsed = make_url(migrate._admin_url())

    assert parsed.username == "codefactory_admin"
    assert parsed.password == "admin:password/with?reserved"
    assert parsed.host == "codefactory-postgres"
    assert parsed.database == "codefactory"


def test_langgraph_host_requires_operator_operations_factory(monkeypatch):
    module = ModuleType("worker_without_factory")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    _configure(monkeypatch, module.__name__)

    with pytest.raises(TypeError, match="must export make_operations"):
        host.create_app()


def test_langgraph_host_composes_standalone_worker_app(monkeypatch):
    module = ModuleType("configured_worker")
    module.make_operations = lambda: WorkflowOperations()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    _configure(monkeypatch, module.__name__)

    app = host.create_app()

    assert any(route.path == "/healthz" for route in app.routes)


def test_langgraph_host_uses_bundled_operations_factory_by_default(monkeypatch):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE")

    app = host.create_app()
    operations = make_operations(github_client=object(), proposal_provider=object())

    assert any(route.path == "/healthz" for route in app.routes)
    assert all(
        callable(operation)
        for operation in (
            operations.gather_context,
            operations.create_plan,
            operations.assess_risk,
            operations.prepare_changes,
            operations.repair_changes,
        )
    )


def test_gpu_inventory_counts_allocatable_gpus_only_on_supported_nodes():
    assert (
        host._gpu_count_from_nodes(
            {
                "items": [
                    {
                        "metadata": {"labels": {"nvidia.com/gpu.product": "Tesla-P40"}},
                        "status": {"allocatable": {"nvidia.com/gpu": "2"}},
                    },
                    {
                        "metadata": {"labels": {"nvidia.com/gpu.product": "Other-GPU"}},
                        "status": {"allocatable": {"nvidia.com/gpu": "8"}},
                    },
                ]
            }
        )
        == 2
    )

    with pytest.raises(ValueError, match="node inventory is invalid"):
        host._gpu_count_from_nodes({})


def test_available_node_memory_uses_allocatable_minus_scheduled_pod_requests():
    nodes = {
        "items": [
            {
                "metadata": {"name": "k8s-node01"},
                "status": {"allocatable": {"memory": "32Gi"}},
            }
        ]
    }
    pods = {
        "items": [
            {
                "spec": {
                    "nodeName": "k8s-node01",
                    "containers": [{"resources": {"requests": {"memory": "4Gi"}}}],
                },
                "status": {"phase": "Running"},
            },
            {
                "spec": {
                    "nodeName": "k8s-node01",
                    "containers": [{"resources": {"requests": {"memory": "2Gi"}}}],
                },
                "status": {"phase": "Pending"},
            },
            {
                "spec": {
                    "nodeName": "k8s-node01",
                    "containers": [{"resources": {"requests": {"memory": "2Gi"}}}],
                    "initContainers": [{"resources": {"requests": {"memory": "5Gi"}}}],
                    "overhead": {"memory": "1Gi"},
                },
                "status": {"phase": "Running"},
            },
            {
                "spec": {
                    "nodeName": "another-node",
                    "containers": [{"resources": {"requests": {"memory": "16Gi"}}}],
                },
                "status": {"phase": "Running"},
            },
            {
                "spec": {
                    "nodeName": "k8s-node01",
                    "containers": [{"resources": {"requests": {"memory": "16Gi"}}}],
                },
                "status": {"phase": "Succeeded"},
            },
            {
                "spec": {
                    "containers": [{"resources": {"requests": {"memory": "16Gi"}}}],
                },
                "status": {"phase": "Pending"},
            },
        ]
    }

    assert host._available_memory_request_max_gib(nodes, pods) == 20


def test_inference_instance_api_model_accepts_large_gpu_context():
    instance = host.InferenceInstanceCreate(
        instance_id="ab234567cd",
        gpu_count=2,
        cpu_enabled=False,
        model_filename="approved.gguf",
        memory_request_gib=8,
        context_size=131072,
        created_by="owner",
    )

    assert instance.context_size == 131072
    with pytest.raises(ValueError):
        host.InferenceInstanceCreate(
            instance_id="ab234567ce",
            gpu_count=1,
            cpu_enabled=False,
            model_filename="approved.gguf",
            context_size=131073,
            created_by="owner",
        )

    cpu_instance = host.InferenceInstanceCreate(
        instance_id="ef234567ab",
        gpu_count=0,
        cpu_enabled=True,
        model_filename="approved.gguf",
        memory_request_gib=8,
        context_size=65536,
        threads=16,
        created_by="owner",
    )
    assert cpu_instance.context_size == 65536
    with pytest.raises(ValueError):
        host.InferenceInstanceCreate(
            instance_id="ef234567ab",
            gpu_count=0,
            cpu_enabled=True,
            model_filename="approved.gguf",
            memory_request_gib=8,
            context_size=65537,
            threads=16,
            created_by="owner",
        )
    assert cpu_instance.threads == 16


def test_inference_capabilities_are_internal_and_fail_closed(monkeypatch):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE")
    app = host.create_app()
    app.state.gpu_inventory_reader = lambda: 2
    app.state.memory_request_max_reader = lambda: 16

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    with TestClient(app) as client:
        assert (
            client.get("/internal/management/inference-capabilities").status_code == 401
        )
        response = client.get(
            "/internal/management/inference-capabilities",
            headers={"Authorization": "Bearer service-token"},
        )

    assert response.status_code == 200
    assert response.json() == {"gpu_count": 2, "memory_request_max_gib": 16}


def test_langgraph_readiness_keeps_management_api_available_without_local_model(
    monkeypatch,
):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE")
    app = host.create_app()
    app.state.proposal_provider = type(
        "UnavailableProvider", (), {"is_ready": lambda self: False}
    )()
    endpoint = next(route.endpoint for route in app.routes if route.path == "/readyz")

    response = asyncio.run(endpoint())

    assert response == {"status": "ok"}


def test_private_management_api_is_authenticated_and_projects_safe_state(monkeypatch):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE")
    metadata_urls = []
    download_submissions = []

    def resolve_metadata(url):
        host.validate_download_url(url)
        metadata_urls.append(url)
        return (
            "https://huggingface.co/org/repo/resolve/main/model.gguf?download=true",
            "a" * 64,
        )

    monkeypatch.setattr(host, "resolve_huggingface_model_file", resolve_metadata)

    class ConfigStore:
        current = AgentConfigSnapshot(AgentConfig(), 0, None, None)

        def __init__(self, _database_url):
            pass

        def get(self):
            return self.current

        def update(self, config, *, updated_by):
            self.current = AgentConfigSnapshot(
                config,
                self.current.version + 1,
                datetime.now(timezone.utc),
                updated_by,
            )
            return self.current

    class RosterStore:
        current = AgentRosterSnapshot(None, 0, None, None)

        def __init__(self, _database_url):
            pass

        def get(self):
            return self.current

        def update(self, roster, *, expected_revision, updated_by):
            if expected_revision != self.current.revision:
                raise ValueError("active roster revision changed")
            self.current = AgentRosterSnapshot(
                roster,
                self.current.revision + 1,
                datetime.now(timezone.utc),
                updated_by,
            )
            return self.current

    class InferenceConfigStore:
        current = {
            "gpu": InferenceInstanceSnapshot(
                InferenceInstanceConfig(
                    instance_id="gpu",
                    gpu_count=2,
                    cpu_enabled=True,
                    model_filename="qwen2.5-32b-instruct-q4_k_m.gguf",
                    threads=2,
                    rollout_status="failed",
                    rollout_error="credential-marker",
                ),
                0,
                None,
                None,
            ),
            "cpu": InferenceInstanceSnapshot(
                InferenceInstanceConfig(
                    instance_id="cpu",
                    gpu_count=0,
                    cpu_enabled=True,
                    model_filename="qwen2.5-0.5b-instruct-q4_k_m.gguf",
                    threads=2,
                    rollout_status="ready",
                ),
                0,
                None,
                None,
            ),
        }

        def __init__(self, _database_url):
            pass

        def get_all(self):
            return self.current

        def get_usable_instance_ids(self):
            return ("cpu",)

        def create(self, config, *, created_by):
            if config.instance_id in self.current:
                raise ValueError("inference instance already exists")
            snapshot = InferenceInstanceSnapshot(
                config,
                1,
                datetime.now(timezone.utc),
                created_by,
            )
            self.current[config.instance_id] = snapshot
            return snapshot

        def delete(self, instance_id):
            if instance_id not in self.current:
                raise ValueError("unknown inference instance")
            if self.current[instance_id].config.rollout_status in {
                "pending",
                "rolling_out",
            }:
                raise ValueError("inference model rollout is active")
            del self.current[instance_id]

        def update(self, instance_id, model_filename, *, updated_by):
            previous = self.current[instance_id]
            config = InferenceInstanceConfig(
                instance_id=instance_id,
                gpu_count=previous.config.gpu_count,
                cpu_enabled=previous.config.cpu_enabled,
                model_filename=model_filename,
                threads=previous.config.threads,
                rollout_status="pending",
            )
            self.current[instance_id] = InferenceInstanceSnapshot(
                config,
                previous.version + 1,
                datetime.now(timezone.utc),
                updated_by,
            )
            return self.current[instance_id]

        def update_context_size(self, instance_id, context_size, *, updated_by):
            previous = self.current[instance_id]
            if previous.config.rollout_status in {"pending", "rolling_out"}:
                raise ValueError("inference model rollout is active")
            if previous.config.workload_status != "ready":
                raise ValueError("inference workload is not ready")
            try:
                config = InferenceInstanceConfig(
                    instance_id=instance_id,
                    gpu_count=previous.config.gpu_count,
                    cpu_enabled=previous.config.cpu_enabled,
                    model_filename=previous.config.model_filename,
                    context_size=context_size,
                    threads=previous.config.threads,
                    workload_status="provisioning",
                )
            except ValueError as error:
                raise ValueError(
                    "context_size is invalid for the instance resource profile"
                ) from error
            self.current[instance_id] = InferenceInstanceSnapshot(
                config,
                previous.version + 1,
                datetime.now(timezone.utc),
                updated_by,
            )
            return self.current[instance_id]

        def claim_workload(self, *, lease_seconds):
            assert lease_seconds == 120
            return SimpleNamespace(
                event_id=UUID("00000000-0000-0000-0000-000000000004"),
                instance_id="gpu",
                gpu_count=2,
                cpu_enabled=True,
                operation="ensure",
                model_filename="model.gguf",
                memory_request_gib=8,
                context_size=8192,
                threads=3,
                lease_token=UUID("00000000-0000-0000-0000-000000000005"),
                attempts=1,
            )

        def acknowledge_workload(
            self, event_id, lease_token, *, succeeded, failure_reason=None
        ):
            assert event_id == UUID("00000000-0000-0000-0000-000000000004")
            assert lease_token == UUID("00000000-0000-0000-0000-000000000005")
            assert succeeded is True
            assert failure_reason is None
            return "succeeded"

    class ModelDownloadStore:
        request = SimpleNamespace(
            request_id=UUID("00000000-0000-0000-0000-000000000001"),
            model_filename="model.gguf",
            model_url="https://huggingface.co/org/repo/model.gguf?token=private-marker",
            model_sha256="a" * 64,
            requested_by="owner-login",
            status="queued",
            public_error=None,
            attempts=0,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        def __init__(self, _database_url):
            pass

        def submit(self, **kwargs):
            download_submissions.append(kwargs)
            return self.request

        def get(self, _request_id):
            return SimpleNamespace(
                **{
                    **vars(self.request),
                    "status": "failed",
                    "public_error": "credential-marker",
                }
            )

        def get_for_owner(self, _request_id, *, requested_by):
            if requested_by != self.request.requested_by:
                return None
            return self.get(_request_id)

        def get_active_for_owner(self, *, requested_by):
            return self.request if requested_by == self.request.requested_by else None

        def get_latest_failed_for_owner(self, *, requested_by):
            if requested_by != self.request.requested_by:
                return None
            return SimpleNamespace(
                **{
                    **vars(self.request),
                    "status": "failed",
                    "public_error": (
                        "Model download stopped after 5 worker attempts; check "
                        "worker health and submit a new request to retry."
                    ),
                    "attempts": 5,
                }
            )

        def claim_rollout(self, *, lease_seconds):
            assert lease_seconds == 120
            return SimpleNamespace(
                event_id=UUID("00000000-0000-0000-0000-000000000002"),
                instance_id="gpu",
                rollout_request_id=self.request.request_id,
                model_filename="model.gguf",
                config_version=1,
                idempotency_key="gpu:1:00000000-0000-0000-0000-000000000001",
                lease_token=UUID("00000000-0000-0000-0000-000000000003"),
                lease_until=datetime.now(timezone.utc),
                attempts=1,
            )

        def acknowledge_rollout(self, event_id, lease_token, *, outcome):
            assert event_id == UUID("00000000-0000-0000-0000-000000000002")
            assert lease_token == UUID("00000000-0000-0000-0000-000000000003")
            assert outcome == "succeeded"
            return outcome

    class FakeSaver:
        @classmethod
        def from_conn_string(cls, _database_url):
            return nullcontext(InMemorySaver())

    monkeypatch.setattr(host, "PostgresAgentConfigStore", ConfigStore)
    monkeypatch.setattr(
        host, "PostgresInferenceInstanceConfigStore", InferenceConfigStore
    )
    monkeypatch.setattr(host, "PostgresModelDownloadStore", ModelDownloadStore)
    monkeypatch.setattr(host, "PostgresAgentRosterStore", RosterStore)
    monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    app = host.create_app()
    app.state.gpu_inventory_reader = lambda: 2
    memory_capacity = {"value": 16}
    memory_reads = []
    app.state.memory_request_max_reader = lambda: (
        memory_reads.append(memory_capacity["value"]) or memory_capacity["value"]
    )
    artifact_requests = []

    def artifact_response(request):
        artifact_requests.append(request)
        return httpx.Response(200, json={"models": ["model.gguf"]})

    app.state.model_artifact_http_transport = httpx.MockTransport(artifact_response)

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    with LangGraphTaskService(
        database_url="postgresql://test",
        operations=WorkflowOperations(),
        postgres_saver_factory=FakeSaver,
    ) as lifecycle:
        lifecycle.invoke(
            {
                "task_id": "task-safe",
                "event_type": "unknown",
                "issue": {"body": "private-issue-payload-marker"},
                "context": {"files": [{"content": "private-source-payload-marker"}]},
            }
        )
        app.state.task_lifecycle = lifecycle
        with TestClient(app) as client:
            assert client.get("/internal/management/agent-config").status_code == 401
            assert client.get("/internal/management/agent-roster").status_code == 401
            assert (
                client.get("/internal/management/inference-instances").status_code
                == 401
            )
            unauthenticated_models = client.get("/internal/management/inference-models")
            headers = {"Authorization": "Bearer service-token"}
            initial = client.get("/internal/management/agent-config", headers=headers)
            updated = client.put(
                "/internal/management/agent-config",
                headers=headers,
                json={
                    "completion_timeout_seconds": 60,
                    "updated_by": "owner-login",
                },
            )
            invalid = client.put(
                "/internal/management/agent-config",
                headers=headers,
                json={
                    "completion_timeout_seconds": 60,
                    "updated_by": "owner-login",
                    "api_token": "secret-marker",
                },
            )
            initial_instances = client.get(
                "/internal/management/inference-instances", headers=headers
            )
            initial_capabilities = client.get(
                "/internal/management/inference-capabilities", headers=headers
            )
            memory_capacity["value"] = 8
            unauthenticated_instance_create = client.post(
                "/internal/management/inference-instances",
                json={
                    "instance_id": "ab234567cd",
                    "gpu_count": 2,
                    "cpu_enabled": True,
                    "model_filename": "model.gguf",
                    "memory_request_gib": 999,
                    "context_size": 8192,
                    "threads": 3,
                    "created_by": "owner-login",
                },
            )
            unauthenticated_context_update = client.put(
                "/internal/management/inference-instances/cpu/context",
                json={"context_size": 2048, "updated_by": "owner-login"},
            )
            invalid_cpu_context = client.put(
                "/internal/management/inference-instances/cpu/context",
                headers=headers,
                json={"context_size": 65537, "updated_by": "owner-login"},
            )
            non_integer_context = client.put(
                "/internal/management/inference-instances/cpu/context",
                headers=headers,
                json={"context_size": 2048.5, "updated_by": "owner-login"},
            )
            updated_context = client.put(
                "/internal/management/inference-instances/cpu/context",
                headers=headers,
                json={"context_size": 4096, "updated_by": "owner-login"},
            )
            context_while_reconciling = client.put(
                "/internal/management/inference-instances/cpu/context",
                headers=headers,
                json={"context_size": 3072, "updated_by": "owner-login"},
            )
            created_instance = client.post(
                "/internal/management/inference-instances",
                headers=headers,
                json={
                    "instance_id": "ab234567cd",
                    "gpu_count": 2,
                    "cpu_enabled": True,
                    "model_filename": "model.gguf",
                    "memory_request_gib": 12,
                    "context_size": 8192,
                    "threads": 3,
                    "created_by": "owner-login",
                },
            )
            oversized_gpu_request = client.post(
                "/internal/management/inference-instances",
                headers=headers,
                json={
                    "instance_id": "ef234567ab",
                    "gpu_count": 3,
                    "cpu_enabled": False,
                    "model_filename": "model.gguf",
                    "memory_request_gib": 8,
                    "context_size": 8192,
                    "created_by": "owner-login",
                },
            )
            oversized_memory_request = client.post(
                "/internal/management/inference-instances",
                headers=headers,
                json={
                    "instance_id": "gh234567cd",
                    "gpu_count": 0,
                    "cpu_enabled": True,
                    "model_filename": "model.gguf",
                    "memory_request_gib": 9,
                    "context_size": 2048,
                    "threads": 2,
                    "created_by": "owner-login",
                },
            )
            deleted_instance = client.delete(
                "/internal/management/inference-instances/ab234567cd",
                headers=headers,
            )
            available_models = client.get(
                "/internal/management/inference-models", headers=headers
            )
            unauthenticated_download = client.post(
                "/internal/management/inference-model-downloads",
                json={
                    "model_filename": "model.gguf",
                    "model_url": "https://huggingface.co/org/repo/model.gguf",
                    "requested_by": "owner-login",
                },
            )
            rejected_download = client.post(
                "/internal/management/inference-model-downloads",
                headers=headers,
                json={
                    "model_filename": "model.gguf",
                    "model_url": "https://user:credential-marker@huggingface.co/model",
                    "requested_by": "owner-login",
                },
            )
            malformed_download = client.post(
                "/internal/management/inference-model-downloads",
                headers=headers,
                json={
                    "model_filename": "model.gguf",
                    "model_url": "https://huggingface.co/model?token=credential-marker",
                    "requested_by": "owner-login",
                },
            )
            submitted_download = client.post(
                "/internal/management/inference-model-downloads",
                headers=headers,
                json={
                    "model_filename": "model.gguf",
                    "model_url": "https://huggingface.co/org/repo/model.gguf",
                    "requested_by": "owner-login",
                },
            )
            download_status = client.get(
                "/internal/management/inference-model-downloads/00000000-0000-0000-0000-000000000001",
                params={"requested_by": "owner-login"},
                headers=headers,
            )
            other_owner_download_status = client.get(
                "/internal/management/inference-model-downloads/00000000-0000-0000-0000-000000000001",
                params={"requested_by": "other-owner"},
                headers=headers,
            )
            active_download_status = client.get(
                "/internal/management/inference-model-downloads/active",
                params={"requested_by": "owner-login"},
                headers=headers,
            )
            latest_failed_download_status = client.get(
                "/internal/management/inference-model-downloads/latest-failed",
                params={"requested_by": "owner-login"},
                headers=headers,
            )
            other_owner_failed_download_status = client.get(
                "/internal/management/inference-model-downloads/latest-failed",
                params={"requested_by": "other-owner"},
                headers=headers,
            )
            legacy_download_route = client.post(
                "/internal/management/inference-instances/gpu/model-downloads",
                headers=headers,
                json={
                    "model_filename": "model.gguf",
                    "model_url": "https://huggingface.co/org/repo/model.gguf",
                    "requested_by": "owner-login",
                },
            )
            unauthenticated_rollout_claim = client.post(
                "/internal/reconciler/inference-model-rollouts/claim",
                json={"lease_seconds": 120},
            )
            wrong_token_rollout_claim = client.post(
                "/internal/reconciler/inference-model-rollouts/claim",
                headers=headers,
                json={"lease_seconds": 120},
            )
            reconciler_headers = {"Authorization": "Bearer rollout-token"}
            rollout_claim = client.post(
                "/internal/reconciler/inference-model-rollouts/claim",
                headers=reconciler_headers,
                json={"lease_seconds": 120},
            )
            rollout_ack = client.post(
                "/internal/reconciler/inference-model-rollouts/00000000-0000-0000-0000-000000000002/ack",
                headers=reconciler_headers,
                json={
                    "lease_token": "00000000-0000-0000-0000-000000000003",
                    "outcome": "succeeded",
                },
            )
            unauthenticated_workload_claim = client.post(
                "/internal/reconciler/inference-workloads/claim",
                json={"lease_seconds": 120},
            )
            workload_claim = client.post(
                "/internal/reconciler/inference-workloads/claim",
                headers=reconciler_headers,
                json={"lease_seconds": 120},
            )
            workload_ack = client.post(
                "/internal/reconciler/inference-workloads/00000000-0000-0000-0000-000000000004/ack",
                headers=reconciler_headers,
                json={
                    "lease_token": "00000000-0000-0000-0000-000000000005",
                    "outcome": "succeeded",
                },
            )
            metrics = client.get(
                "/internal/management/inference-metrics", headers=headers
            )
            updated_instance = client.put(
                "/internal/management/inference-instances/gpu",
                headers=headers,
                json={
                    "instance_id": "gpu",
                    "model_filename": "new-gpu-model.gguf",
                    "updated_by": "owner-login",
                },
            )
            initial_roster = client.get(
                "/internal/management/agent-roster", headers=headers
            )
            unavailable_roster_payload = _roster_payload()
            unavailable_roster_payload["instance_assignments"]["repair"] = "missing"
            unavailable_roster = client.put(
                "/internal/management/agent-roster",
                headers=headers,
                json={
                    "roster": unavailable_roster_payload,
                    "expected_revision": 0,
                    "updated_by": "owner-login",
                },
            )
            updated_roster = client.put(
                "/internal/management/agent-roster",
                headers=headers,
                json={
                    "roster": _roster_payload(),
                    "expected_revision": 0,
                    "updated_by": "owner-login",
                },
            )
            unsupported_profile = _roster_payload()
            unsupported_profile["agents"][0]["tool_profile"] = "shell"
            invalid_roster = client.put(
                "/internal/management/agent-roster",
                headers=headers,
                json={
                    "roster": unsupported_profile,
                    "expected_revision": 1,
                    "updated_by": "owner-login",
                },
            )
            stale_roster = client.put(
                "/internal/management/agent-roster",
                headers=headers,
                json={
                    "roster": _roster_payload(),
                    "expected_revision": 0,
                    "updated_by": "owner-login",
                },
            )
            listing = client.get("/internal/management/executions", headers=headers)
            detail = client.get(
                "/internal/management/executions/task-safe", headers=headers
            )
            active_instance_delete = client.delete(
                "/internal/management/inference-instances/gpu", headers=headers
            )
            missing_instance_delete = client.delete(
                "/internal/management/inference-instances/gpu-extra", headers=headers
            )

    assert initial.status_code == 200
    assert initial.json() == {
        "config": {
            "completion_timeout_seconds": 45,
        },
        "version": 0,
        "updated_at": None,
        "updated_by": None,
    }
    assert updated.status_code == 200
    assert updated.json()["config"] == {
        "completion_timeout_seconds": 60,
    }
    assert updated.json()["version"] == 1
    assert updated.json()["updated_by"] == "owner-login"
    assert initial_instances.status_code == updated_instance.status_code == 200
    assert initial_capabilities.json()["memory_request_max_gib"] == 16
    assert unauthenticated_instance_create.status_code == 401
    assert unauthenticated_context_update.status_code == 401
    assert invalid_cpu_context.status_code == 422
    assert non_integer_context.status_code == 422
    assert updated_context.status_code == 200
    assert updated_context.json()["config"]["context_size"] == 4096
    assert updated_context.json()["config"]["workload_status"] == "provisioning"
    assert context_while_reconciling.status_code == 409
    assert created_instance.status_code == 201
    assert oversized_gpu_request.status_code == 422
    assert oversized_memory_request.status_code == 201
    assert created_instance.json()["config"]["instance_id"] == "ab234567cd"
    assert created_instance.json()["config"]["memory_request_gib"] == 12
    assert oversized_memory_request.json()["config"]["memory_request_gib"] == 9
    assert memory_reads == [16]
    assert deleted_instance.status_code == 200
    assert deleted_instance.json() == {
        "deletion_queued": True,
        "instance_id": "ab234567cd",
        "workload_status": "deleting",
    }
    assert active_instance_delete.status_code == 409
    assert missing_instance_delete.status_code == 404
    assert unauthenticated_models.status_code == 401
    assert available_models.status_code == 200
    assert available_models.json() == {"models": ["model.gguf"]}
    assert len(artifact_requests) == 1
    assert artifact_requests[0].headers["Authorization"] == "Bearer rollout-token"
    assert initial_instances.json()["instances"][0]["config"]["rollout_error"] == (
        "Model rollout failed; verify the inference deployment and retry."
    )
    assert "credential-marker" not in initial_instances.text
    assert unauthenticated_download.status_code == 401
    assert rejected_download.status_code == 422
    assert "credential-marker" not in rejected_download.text
    assert malformed_download.status_code == 422
    assert "credential-marker" not in malformed_download.text
    assert submitted_download.status_code == 202
    assert download_status.status_code == 200
    assert other_owner_download_status.status_code == 404
    assert active_download_status.status_code == 200
    assert latest_failed_download_status.status_code == 200
    assert other_owner_failed_download_status.status_code == 200
    assert active_download_status.json()["request"]["request_id"] == (
        "00000000-0000-0000-0000-000000000001"
    )
    assert latest_failed_download_status.json()["request"]["status"] == "failed"
    assert latest_failed_download_status.json()["request"]["attempts"] == 5
    assert other_owner_failed_download_status.json() == {"request": None}
    assert legacy_download_route.status_code == 404
    assert metadata_urls == ["https://huggingface.co/org/repo/model.gguf"]
    assert download_submissions == [
        {
            "model_filename": "model.gguf",
            "model_url": "https://huggingface.co/org/repo/resolve/main/model.gguf?download=true",
            "model_sha256": "a" * 64,
            "requested_by": "owner-login",
        }
    ]
    assert download_status.status_code == 200
    assert "model_url" not in submitted_download.json()
    assert "instance_id" not in submitted_download.json()
    assert "private-marker" not in submitted_download.text
    assert download_status.json()["public_error"] == (
        "Model download failed; verify artifact availability and retry."
    )
    assert "credential-marker" not in download_status.text
    assert unauthenticated_rollout_claim.status_code == 401
    assert wrong_token_rollout_claim.status_code == 401
    assert rollout_claim.status_code == 200
    assert rollout_claim.json()["event"]["instance_id"] == "gpu"
    assert rollout_claim.json()["event"]["model_filename"] == "model.gguf"
    assert rollout_claim.json()["event"]["config_version"] == 1
    assert rollout_claim.json()["event"]["idempotency_key"].startswith("gpu:1:")
    assert rollout_ack.status_code == 200
    assert rollout_ack.json()["status"] == "succeeded"
    assert unauthenticated_workload_claim.status_code == 401
    assert workload_claim.status_code == 200
    assert workload_claim.json()["event"]["operation"] == "ensure"
    assert workload_ack.status_code == 200, workload_ack.text
    assert workload_ack.json()["status"] == "succeeded"
    assert metrics.status_code == 200
    assert [item["instance_id"] for item in metrics.json()["instances"]] == [
        "gpu",
        "cpu",
        "gh234567cd",
    ]
    assert all(
        item["ram_used_bytes"]["status"] == "unavailable"
        for item in metrics.json()["instances"]
    )
    assert [
        item["config"]["model_filename"]
        for item in initial_instances.json()["instances"]
    ] == [
        "qwen2.5-32b-instruct-q4_k_m.gguf",
        "qwen2.5-0.5b-instruct-q4_k_m.gguf",
    ]
    assert updated_instance.json()["config"]["model_filename"] == "new-gpu-model.gguf"
    assert InferenceConfigStore.current["cpu"].config.model_filename == (
        "qwen2.5-0.5b-instruct-q4_k_m.gguf"
    )
    assert invalid.status_code == 422
    assert initial_roster.status_code == 200
    assert initial_roster.json() == {
        "roster": None,
        "available_instances": ["cpu"],
        "revision": 0,
        "updated_at": None,
        "updated_by": None,
    }
    assert unavailable_roster.status_code == 422
    assert unavailable_roster.json()["detail"] == (
        "an assigned inference instance is missing or unavailable"
    )
    assert updated_roster.status_code == 200
    assert updated_roster.json()["revision"] == 1
    assert updated_roster.json()["available_instances"] == ["cpu"]
    assert invalid_roster.status_code == 422
    assert stale_roster.status_code == 409
    assert listing.status_code == detail.status_code == 200
    assert listing.json()["executions"][0]["thread_id"] == "task-safe"
    assert detail.json()["thread_id"] == "task-safe"
    assert "private-issue-payload-marker" not in listing.text + detail.text
    assert "private-source-payload-marker" not in listing.text + detail.text
    assert "secret-marker" not in updated.text


def test_no_ci_resolution_endpoint_persists_authenticated_operator_audit(monkeypatch):
    _configure(monkeypatch, "unused_worker_module")
    monkeypatch.delenv("WORKFLOW_OPERATIONS_MODULE")

    class ConfigStore:
        def __init__(self, _database_url):
            pass

    class FakeSaver:
        @classmethod
        def from_conn_string(cls, _database_url):
            return nullcontext(InMemorySaver())

    monkeypatch.setattr(host, "PostgresAgentConfigStore", ConfigStore)
    app = host.create_app()

    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    operations = WorkflowOperations(
        gather_context=lambda _: {},
        create_plan=lambda _: {},
        assess_risk=lambda _: {},
        prepare_changes=lambda _: {},
    )

    class RosterStore:
        def resolve_for_task(self, _task_id):
            return {"revision": 1, "profiles": {}}

    with LangGraphTaskService(
        database_url="postgresql://test",
        operations=operations,
        publish_pr=lambda _: {
            "pull_request_id": "pr-17",
            "head_sha": "head-1",
            "ci_head_sha": "head-1",
            "ci_checks": [],
            "ci_complete": True,
        },
        postgres_saver_factory=FakeSaver,
        agent_roster_store=RosterStore(),
    ) as lifecycle:
        ready = lifecycle.invoke(
            {
                "task_id": "task-no-ci",
                "task_status": "ready",
                "event_type": "ready",
                "target_repositories": ["example/project"],
            }
        )
        assert ready["workflow_status"] == "no_ci_checks"
        app.state.task_lifecycle = lifecycle
        with TestClient(app) as client:
            path = "/internal/management/executions/task-no-ci/resolve-no-ci"
            body = {"actor": "verified-owner", "decision": "proceed_without_ci"}
            unauthorized = client.post(path, json=body)
            resolved = client.post(
                path,
                headers={"Authorization": "Bearer service-token"},
                json=body,
            )
            duplicate = client.post(
                path,
                headers={"Authorization": "Bearer service-token"},
                json=body,
            )
            detail = client.get(
                "/internal/management/executions/task-no-ci",
                headers={"Authorization": "Bearer service-token"},
            )

    assert unauthorized.status_code == 401
    assert resolved.status_code == 200
    assert resolved.json() == {"resolved": True}
    assert duplicate.status_code == 409
    audit = detail.json()["checkpoints"][0]["no_ci_resolution"]
    assert audit["actor"] == "verified-owner"
    assert audit["decision"] == "proceed_without_ci"
    assert audit["pull_request_id"] == "pr-17"
    assert audit["decided_at"].startswith("2026-11-")
    assert any(
        checkpoint["event_type"] == "resolve_no_ci"
        and checkpoint["event_status"] == "no_ci_resolved"
        for checkpoint in detail.json()["checkpoints"]
    )
