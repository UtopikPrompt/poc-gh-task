from datetime import datetime, timezone
from uuid import uuid4

import pytest

from langgraph_service.inference_config import (
    InferenceInstanceConfig,
    inference_service_name,
)
from langgraph_service.storage.inference_config_store import (
    PostgresInferenceInstanceConfigStore,
    WORKLOAD_CONTEXT_MEMORY_FAILURE,
    WORKLOAD_INSUFFICIENT_CPU_FAILURE,
)


GPU_MODEL = "qwen2.5-32b-instruct-q4_k_m.gguf"
CPU_MODEL = "qwen2.5-0.5b-instruct-q4_k_m.gguf"


def test_inference_config_store_lists_only_active_workload_and_model_ready_instances():
    state = {"query": None}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            assert parameters == ()

        def fetchall(self):
            return [
                {"instance_id": "cpu", "gpu_count": 0},
                {"instance_id": "gpu", "gpu_count": 2},
            ]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    usable_instances = store.get_usable_instances()
    assert usable_instances == {"cpu": 0, "gpu": 2}
    assert store.get_usable_instance_ids() == ("cpu", "gpu")
    query = state["query"]
    assert "SELECT instance_id, gpu_count" in query
    assert "is_active" in query
    assert "workload_status = 'ready'" in query
    assert "rollout_status IN ('not_requested', 'ready')" in query
    assert "download_status = 'ready'" in query


def test_inference_runtime_options_allow_gpu_cpu_and_combined_resources():
    gpu = InferenceInstanceConfig(
        instance_id="cpu-named-gpu-workload",
        gpu_count=2,
        cpu_enabled=False,
        model_filename=GPU_MODEL,
        context_size=131072,
    )
    assert gpu.context_size == 131072
    with pytest.raises(ValueError):
        InferenceInstanceConfig(
            instance_id="gpu-too-large",
            gpu_count=1,
            cpu_enabled=False,
            model_filename=GPU_MODEL,
            context_size=131073,
        )
    assert gpu.threads is None

    combined = InferenceInstanceConfig(
        instance_id="combined",
        gpu_count=1,
        cpu_enabled=True,
        model_filename=GPU_MODEL,
        memory_request_gib=12,
        context_size=8192,
        threads=8,
    )
    assert combined.gpu_count == 1
    assert combined.cpu_enabled is True
    assert combined.memory_request_gib == 12
    assert combined.threads == 8
    combined_large_context = InferenceInstanceConfig(
        instance_id="combined-large-context",
        gpu_count=1,
        cpu_enabled=True,
        model_filename=GPU_MODEL,
        memory_request_gib=12,
        context_size=131072,
        threads=8,
    )
    assert combined_large_context.context_size == 131072
    with pytest.raises(ValueError):
        InferenceInstanceConfig(
            instance_id="combined-too-large",
            gpu_count=1,
            cpu_enabled=True,
            model_filename=GPU_MODEL,
            memory_request_gib=12,
            context_size=131073,
            threads=8,
        )

    cpu_large_context = InferenceInstanceConfig(
        instance_id="cpu-new",
        gpu_count=0,
        cpu_enabled=True,
        model_filename=CPU_MODEL,
        context_size=65536,
        threads=2,
    )
    assert cpu_large_context.context_size == 65536
    with pytest.raises(ValueError):
        InferenceInstanceConfig(
            instance_id="cpu-new",
            gpu_count=0,
            cpu_enabled=True,
            model_filename=CPU_MODEL,
            context_size=65537,
            threads=2,
        )
    cpu_many_threads = InferenceInstanceConfig(
        instance_id="cpu-new",
        gpu_count=0,
        cpu_enabled=True,
        model_filename=CPU_MODEL,
        context_size=1024,
        threads=16,
    )
    assert cpu_many_threads.threads == 16

    with pytest.raises(ValueError, match="combined GPU/CPU profile limit"):
        InferenceInstanceConfig(
            instance_id="combined",
            gpu_count=1,
            cpu_enabled=True,
            model_filename=GPU_MODEL,
            context_size=1024,
            threads=9,
        )

    cpu = InferenceInstanceConfig(
        instance_id="gpu-named-cpu-workload",
        gpu_count=0,
        cpu_enabled=True,
        model_filename=CPU_MODEL,
        context_size=65536,
        threads=4,
    )
    assert cpu.gpu_count == 0

    with pytest.raises(ValueError, match="at least one compute resource"):
        InferenceInstanceConfig(
            instance_id="empty",
            gpu_count=0,
            cpu_enabled=False,
            model_filename=CPU_MODEL,
        )


def test_new_instance_names_are_compact_and_keep_legacy_resource_names():
    assert inference_service_name("ab234567cd") == "llama-cpp-server-ab234567cd"
    assert inference_service_name("gpu") == "llama-cpp-server"
    assert inference_service_name("cpu") == "llama-cpp-server-cpu"


def test_inference_config_store_reads_both_instances_and_updates_only_one():
    state = {
        "rows": {
            "gpu": {
                "instance_id": "gpu",
                "gpu_count": 2,
                "memory_request_gib": 56,
                "cpu_enabled": True,
                "model_filename": GPU_MODEL,
                "threads": 2,
                "version": 0,
                "rollout_status": "not_requested",
                "context_size": 16384,
                "workload_status": "ready",
                "updated_at": None,
                "updated_by": None,
            },
            "cpu": {
                "instance_id": "cpu",
                "gpu_count": 0,
                "memory_request_gib": 2,
                "cpu_enabled": True,
                "model_filename": CPU_MODEL,
                "threads": 2,
                "version": 0,
                "rollout_status": "not_requested",
                "workload_status": "ready",
                "updated_at": None,
                "updated_by": None,
            },
            "gpu-secondary": {
                "instance_id": "gpu-secondary",
                "gpu_count": 2,
                "memory_request_gib": 56,
                "cpu_enabled": False,
                "model_filename": GPU_MODEL,
                "threads": None,
                "version": 0,
                "rollout_status": "not_requested",
                "workload_status": "ready",
                "updated_at": None,
                "updated_by": None,
            },
            "cpu-secondary": {
                "instance_id": "cpu-secondary",
                "gpu_count": 0,
                "memory_request_gib": 2,
                "cpu_enabled": True,
                "model_filename": CPU_MODEL,
                "threads": 2,
                "version": 0,
                "rollout_status": "not_requested",
                "workload_status": "ready",
                "updated_at": None,
                "updated_by": None,
            },
        },
        "query": "",
        "queries": [],
        "outbox": [],
        "parameters": (),
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["queries"].append(query)
            state["parameters"] = parameters
            if query.startswith("INSERT"):
                state["outbox"].append(parameters)
            if query.startswith("UPDATE"):
                filename, version, rollout_request_id, login, instance = parameters
                row = state["rows"][instance]
                row.update(
                    model_filename=filename,
                    version=version,
                    rollout_status="pending",
                    rollout_request_id=rollout_request_id,
                    updated_at=datetime.now(timezone.utc),
                    updated_by=login,
                )

        def fetchall(self):
            return list(state["rows"].values())

        def fetchone(self):
            query = state["query"]
            if query.startswith("SELECT"):
                return state["rows"].get(state["parameters"][0])
            instance = state["parameters"][-1]
            return state["rows"].get(instance)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    initial = store.get_all()
    saved = store.update(
        "gpu",
        "new-model.gguf",
        updated_by="owner",
    )
    current = store.get_all()

    assert initial["gpu"].config.model_filename == GPU_MODEL
    assert initial["cpu"].config.model_filename == CPU_MODEL
    assert initial["gpu-secondary"].config.model_filename == GPU_MODEL
    assert initial["cpu-secondary"].config.model_filename == CPU_MODEL
    assert saved.version == 1
    assert saved.updated_by == "owner"
    assert saved.config.rollout_status == "pending"
    assert saved.config.context_size == 16384
    assert saved.config.rollout_request_id is not None
    assert current["gpu"].config.model_filename == "new-model.gguf"
    assert current["cpu"].config.model_filename == CPU_MODEL
    assert current["gpu-secondary"].config.model_filename == GPU_MODEL
    assert current["cpu-secondary"].config.model_filename == CPU_MODEL
    update_query = next(
        query for query in state["queries"] if query.startswith("UPDATE")
    )
    assert "WHERE instance_id = %s" in update_query
    assert "rollout_status NOT IN ('pending', 'rolling_out')" in update_query
    assert any("inference_model_rollout_outbox" in query for query in state["queries"])
    assert state["outbox"][0][2:] == (
        "gpu",
        "new-model.gguf",
        1,
        f"gpu:1:{saved.config.rollout_request_id}",
    )

    with pytest.raises(ValueError, match="inference model rollout is active"):
        store.update(
            "gpu",
            "new-model.gguf",
            updated_by="owner",
        )

    state["rows"]["gpu"]["rollout_status"] = "not_requested"
    reapplied = store.update(
        "gpu",
        "new-model.gguf",
        updated_by="owner",
    )
    assert reapplied.version == 2
    assert reapplied.config.rollout_status == "pending"
    assert len(state["outbox"]) == 2

    state["rows"]["gpu"]["rollout_status"] = "failed"
    retried = store.update(
        "gpu",
        "new-model.gguf",
        updated_by="owner",
    )
    assert retried.version == 3
    assert retried.config.rollout_status == "pending"
    assert len(state["outbox"]) == 3


@pytest.mark.parametrize(
    ("rollout_status", "workload_status", "error"),
    [
        ("pending", "ready", "inference model rollout is active"),
        ("not_requested", "provisioning", "inference workload is not ready"),
        ("not_requested", "deleting", "inference workload is not ready"),
    ],
)
def test_context_update_rejects_conflicting_instance_states(
    rollout_status, workload_status, error
):
    state = {
        "queries": [],
        "outbox": [],
        "query": "",
        "parameters": (),
        "row": {
            "instance_id": "gpu",
            "model_filename": GPU_MODEL,
            "gpu_count": 1,
            "memory_request_gib": 56,
            "cpu_enabled": False,
            "context_size": 8192,
            "threads": None,
            "version": 3,
            "rollout_status": rollout_status,
            "rollout_request_id": None,
            "rollout_error": None,
            "workload_status": workload_status,
            "workload_error": None,
            "updated_at": None,
            "updated_by": "owner",
            "is_active": True,
        },
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["queries"].append(query)
            state["parameters"] = parameters
            if query.startswith("INSERT"):
                state["outbox"].append(parameters)

        def fetchone(self):
            if state["query"].startswith("SELECT"):
                return state["row"]
            return None

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    with pytest.raises(ValueError, match=error):
        store.update_context_size("gpu", 16384, updated_by="owner")
    assert state["outbox"] == []


def test_context_update_persists_and_queues_workload_ensure():
    state = {
        "queries": [],
        "outbox": [],
        "query": "",
        "parameters": (),
        "row": {
            "instance_id": "gpu",
            "model_filename": GPU_MODEL,
            "gpu_count": 1,
            "memory_request_gib": 56,
            "cpu_enabled": False,
            "context_size": 8192,
            "threads": None,
            "version": 3,
            "rollout_status": "not_requested",
            "rollout_request_id": None,
            "rollout_error": None,
            "workload_status": "ready",
            "workload_error": None,
            "updated_at": None,
            "updated_by": "owner",
            "is_active": True,
        },
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["queries"].append(query)
            state["parameters"] = parameters
            if query.startswith("UPDATE"):
                context_size, updated_by, _instance_id = parameters
                state["row"].update(
                    context_size=context_size,
                    version=state["row"]["version"] + 1,
                    workload_status="provisioning",
                    updated_by=updated_by,
                )
            elif query.startswith("INSERT"):
                state["outbox"].append(parameters)

        def fetchone(self):
            return state["row"]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    updated = store.update_context_size("gpu", 16384, updated_by="owner")

    assert updated.config.context_size == 16384
    assert updated.config.workload_status == "provisioning"
    assert updated.version == 4
    assert updated.updated_by == "owner"
    assert len(state["outbox"]) == 1
    assert state["outbox"][0][1] == "gpu"
    assert any("FOR UPDATE" in query for query in state["queries"])
    assert any(
        "workload_status = 'provisioning'" in query for query in state["queries"]
    )


def test_context_update_accepts_cpu_context_at_profile_limit():
    state = {
        "row": {
            "instance_id": "cpu",
            "model_filename": CPU_MODEL,
            "gpu_count": 0,
            "memory_request_gib": 2,
            "cpu_enabled": True,
            "context_size": 1024,
            "threads": 2,
            "version": 1,
            "rollout_status": "not_requested",
            "rollout_request_id": None,
            "rollout_error": None,
            "workload_status": "ready",
            "workload_error": None,
            "updated_at": None,
            "updated_by": "owner",
            "is_active": True,
        },
        "query": "",
        "outbox": [],
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            if query.startswith("INSERT"):
                state["outbox"].append(parameters)

        def fetchone(self):
            return state["row"]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    store.update_context_size("cpu", 4096, updated_by="owner")
    assert state["outbox"]


def test_inference_config_store_creates_and_soft_deletes_instances_safely():
    state = {
        "rows": {
            "gpu": {
                "instance_id": "gpu",
                "gpu_count": 2,
                "memory_request_gib": 56,
                "cpu_enabled": True,
                "model_filename": GPU_MODEL,
                "threads": 2,
                "version": 0,
                "rollout_status": "not_requested",
                "download_status": "ready",
                "updated_at": None,
                "updated_by": None,
                "is_active": True,
                "workload_status": "ready",
            },
            "cpu": {
                "instance_id": "cpu",
                "gpu_count": 0,
                "memory_request_gib": 2,
                "cpu_enabled": True,
                "model_filename": CPU_MODEL,
                "threads": 2,
                "version": 0,
                "rollout_status": "not_requested",
                "download_status": "ready",
                "updated_at": None,
                "updated_by": None,
                "is_active": True,
                "workload_status": "ready",
            },
        },
        "query": "",
        "parameters": (),
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["parameters"] = parameters
            if "inference_instance_config" in query and query.startswith("INSERT"):
                (
                    instance_id,
                    filename,
                    gpu_count,
                    cpu_enabled,
                    memory_request_gib,
                    context_size,
                    threads,
                    login,
                ) = parameters
                state["rows"][instance_id] = {
                    "instance_id": instance_id,
                    "model_filename": filename,
                    "gpu_count": gpu_count,
                    "cpu_enabled": cpu_enabled,
                    "memory_request_gib": memory_request_gib,
                    "context_size": context_size,
                    "threads": threads,
                    "version": 1,
                    "rollout_status": "not_requested",
                    "rollout_request_id": None,
                    "rollout_error": None,
                    "download_status": "ready",
                    "updated_at": datetime.now(timezone.utc),
                    "updated_by": login,
                    "is_active": True,
                    "workload_status": "provisioning",
                }
            elif query.startswith("UPDATE") and "SET model_filename" in query:
                instance_id = parameters[-1]
                state["rows"][instance_id].update(
                    model_filename=parameters[0],
                    gpu_count=parameters[1],
                    cpu_enabled=parameters[2],
                    memory_request_gib=parameters[3],
                    context_size=parameters[4],
                    threads=parameters[5],
                    version=2,
                    updated_by=parameters[6],
                    is_active=True,
                    workload_status="provisioning",
                )
            elif "inference_workload_outbox" in query:
                state.setdefault("workload_events", []).append(parameters)
            elif query.startswith("UPDATE"):
                row = state["rows"][parameters[0]]
                row["is_active"] = False
                row["workload_status"] = "deleting"

        def fetchall(self):
            return [row for row in state["rows"].values() if row["is_active"]]

        def fetchone(self):
            query = state["query"]
            if "count(*)" in query:
                return {
                    "active_count": sum(
                        row["is_active"] for row in state["rows"].values()
                    )
                }
            if query.startswith("UPDATE") and "SET model_filename" in query:
                return state["rows"].get(state["parameters"][-1])
            instance_id = state["parameters"][0]
            row = state["rows"].get(instance_id)
            if "AND is_active" in query and row is not None and not row["is_active"]:
                return None
            return row

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    created = store.create(
        InferenceInstanceConfig(
            instance_id="ab234567cd",
            gpu_count=1,
            cpu_enabled=False,
            model_filename=GPU_MODEL,
        ),
        created_by="owner",
    )

    assert created.version == 1
    assert created.updated_by == "owner"
    assert created.config.rollout_status == "not_requested"
    assert created.config.workload_status == "provisioning"
    assert created.config.context_size == 1024
    assert created.config.threads is None
    assert state["workload_events"][-1][1:] == ("ab234567cd",)
    with pytest.raises(ValueError):
        store.create(
            InferenceInstanceConfig(
                instance_id="gpu-extra",
                gpu_count=1,
                cpu_enabled=False,
                model_filename=GPU_MODEL,
            ),
            created_by="owner",
        )
    with pytest.raises(ValueError, match="inference instance already exists"):
        store.create(
            InferenceInstanceConfig(
                instance_id="ab234567cd",
                gpu_count=1,
                cpu_enabled=False,
                model_filename=GPU_MODEL,
            ),
            created_by="owner",
        )

    state["rows"]["ab234567cd"]["download_status"] = "downloading"
    with pytest.raises(ValueError, match="inference model download is active"):
        store.delete("ab234567cd")
    state["rows"]["ab234567cd"]["download_status"] = "ready"
    state["rows"]["ab234567cd"]["rollout_status"] = "pending"
    with pytest.raises(ValueError, match="inference model rollout is active"):
        store.delete("ab234567cd")
    state["rows"]["ab234567cd"]["rollout_status"] = "not_requested"
    state["rows"]["ab234567cd"]["workload_status"] = "provisioning"
    store.delete("ab234567cd")

    assert "ab234567cd" not in store.get_all()
    assert state["rows"]["ab234567cd"]["is_active"] is False
    assert state["rows"]["ab234567cd"]["workload_status"] == "deleting"
    with pytest.raises(ValueError, match="inference workload deletion is active"):
        store.delete("ab234567cd")
    state["rows"]["ab234567cd"]["workload_status"] = "failed"
    store.delete("ab234567cd")
    assert state["rows"]["ab234567cd"]["workload_status"] == "deleting"
    with pytest.raises(ValueError, match="unknown inference instance"):
        store.update(
            "ab234567cd",
            GPU_MODEL,
            updated_by="owner",
        )
    state["rows"]["ab234567cd"]["workload_status"] = "deleted"
    recreated = store.create(
        InferenceInstanceConfig(
            instance_id="ab234567cd",
            gpu_count=1,
            cpu_enabled=True,
            model_filename=GPU_MODEL,
            context_size=8192,
            threads=3,
        ),
        created_by="owner",
    )
    assert recreated.version == 2
    assert recreated.config.workload_status == "provisioning"
    assert recreated.config.context_size == 8192
    assert recreated.config.threads == 3
    state["rows"]["ab234567cd"]["workload_status"] = "ready"
    store.delete("ab234567cd")
    store.delete("gpu")
    store.delete("cpu")
    assert not store.get_all()


def test_inference_workload_queue_claims_and_acknowledges_with_a_lease():
    event_id = uuid4()
    lease_token = uuid4()
    state = {
        "query": "",
        "parameters": (),
        "queries": [],
        "executions": [],
        "lease_active": True,
        "attempts": 3,
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["parameters"] = parameters
            state["queries"].append(query)
            state["executions"].append((query, parameters))

        def fetchone(self):
            if "inference_workload_outbox AS event" in state["query"]:
                return {
                    "event_id": event_id,
                    "instance_id": "gpu-secondary",
                    "gpu_count": 2,
                    "cpu_enabled": True,
                    "operation": state.get("operation", "ensure"),
                    "attempts": state["attempts"] - 1,
                    "model_filename": GPU_MODEL,
                    "memory_request_gib": 56,
                    "context_size": 8192,
                    "threads": 3,
                }
            if "completed_lease_token" in state["query"]:
                return {
                    "instance_id": "gpu-secondary",
                    "operation": state.get("operation", "ensure"),
                    "status": "leased",
                    "lease_token": lease_token,
                    "completed_lease_token": None,
                    "lease_active": state["lease_active"],
                    "attempts": state["attempts"],
                }
            return None

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresInferenceInstanceConfigStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    claim = store.claim_workload(120)
    assert claim is not None
    assert claim.event_id == event_id
    assert claim.instance_id == "gpu-secondary"
    assert claim.gpu_count == 2
    assert claim.cpu_enabled is True
    assert claim.operation == "ensure"
    assert claim.attempts == 3
    assert claim.context_size == 8192
    assert claim.threads == 3
    claim_query = state["queries"][1]
    assert "attempts >= %s" in state["queries"][0]
    assert "status = 'failed'" in state["queries"][0]
    assert "FOR UPDATE OF event, config SKIP LOCKED" in claim_query
    assert "event.attempts < %s" in claim_query
    assert "event.operation = 'ensure' AND config.is_active" in claim_query
    assert "event.operation = 'delete' AND NOT config.is_active" in claim_query
    assert "active_event.lease_until > now()" in claim_query
    assert state["queries"][2].find("lease_until") > 0

    assert (
        store.acknowledge_workload(event_id, lease_token, succeeded=True) == "succeeded"
    )
    assert any("completed_lease_token = %s" in query for query in state["queries"])

    assert (
        store.acknowledge_workload(
            event_id,
            lease_token,
            succeeded=False,
            failure_reason="context_memory",
        )
        == "failed"
    )
    assert state["executions"][-1][1][1] == WORKLOAD_CONTEXT_MEMORY_FAILURE

    for attempts, retry_delay in ((1, 30), (2, 60), (3, 120), (4, 240)):
        state["attempts"] = attempts
        assert (
            store.acknowledge_workload(
                event_id,
                lease_token,
                succeeded=False,
                failure_reason="insufficient_cpu",
            )
            == "retrying"
        )
        assert state["executions"][-1][1][1] == WORKLOAD_INSUFFICIENT_CPU_FAILURE
        assert state["executions"][-2][1][3] == retry_delay
        assert state["executions"][-1][1][0] == "provisioning"

    state["attempts"] = 3
    state["operation"] = "delete"
    assert (
        store.acknowledge_workload(
            event_id,
            lease_token,
            succeeded=False,
            failure_reason="transient",
        )
        == "retrying"
    )
    assert state["executions"][-1][1][0] == "deleting"

    state["attempts"] = 3
    assert (
        store.acknowledge_workload(
            event_id,
            lease_token,
            succeeded=False,
            failure_reason="insufficient_gpu",
        )
        == "retrying"
    )
    assert "GPU capacity" in state["executions"][-1][1][1]

    state["attempts"] = 5
    assert (
        store.acknowledge_workload(
            event_id,
            lease_token,
            succeeded=False,
            failure_reason="insufficient_memory",
        )
        == "failed"
    )
    assert "after 5 attempts" in state["executions"][-1][1][1]

    state["lease_active"] = False
    with pytest.raises(ValueError, match="inference workload lease is stale"):
        store.acknowledge_workload(event_id, lease_token, succeeded=False)
