from datetime import datetime, timezone
from uuid import uuid4

import pytest

from langgraph_service.storage.model_download_store import (
    MODEL_DOWNLOAD_MAX_ATTEMPTS,
    MODEL_DOWNLOAD_RETRY_BASE_SECONDS,
    MODEL_DOWNLOAD_RETRY_MAX_SECONDS,
    PUBLIC_FAILURES,
    PostgresModelDownloadStore,
    validate_download_transition,
)


def test_download_status_transition_contract_is_explicit():
    for current, target in (
        ("queued", "downloading"),
        ("downloading", "downloading"),
        ("downloading", "verifying"),
        ("verifying", "downloading"),
        ("verifying", "ready"),
        ("queued", "failed"),
        ("downloading", "failed"),
        ("verifying", "failed"),
    ):
        validate_download_transition(current, target)

    for current, target in (
        ("queued", "ready"),
        ("downloading", "ready"),
        ("ready", "downloading"),
        ("failed", "ready"),
    ):
        with pytest.raises(ValueError, match="cannot transition"):
            validate_download_transition(current, target)


def test_failure_messages_are_fixed_safe_text():
    assert set(PUBLIC_FAILURES) == {
        "hash_mismatch",
        "too_large",
        "policy_rejected",
        "download_failed",
        "worker_crashed",
    }
    assert all("token" not in message.lower() for message in PUBLIC_FAILURES.values())
    assert all("https://" not in message for message in PUBLIC_FAILURES.values())


def test_download_status_lookups_are_scoped_to_the_request_owner():
    now = datetime.now(timezone.utc)
    request_id = uuid4()
    row = {
        "request_id": request_id,
        "instance_id": None,
        "model_filename": "model.gguf",
        "model_url": "https://huggingface.co/org/repo/model.gguf",
        "model_sha256": "a" * 64,
        "requested_by": "owner",
        "status": "downloading",
        "public_error": None,
        "attempts": 1,
        "created_at": now,
        "updated_at": now,
    }
    state = {"query": "", "parameters": (), "queries": []}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["query"] = query
            state["parameters"] = parameters
            state["queries"].append(query)

        def fetchone(self):
            query = state["query"]
            parameters = state["parameters"]
            if not query.startswith("SELECT") or parameters[-1] != row["requested_by"]:
                return None
            if "status IN ('queued', 'downloading', 'verifying')" in query and row[
                "status"
            ] not in {"queued", "downloading", "verifying"}:
                return None
            if "status = 'failed'" in query and row["status"] != "failed":
                return None
            if "request_id = %s" in query and parameters[0] != request_id:
                return None
            return row

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    assert (
        store.get_for_owner(request_id, requested_by="owner").request_id == request_id
    )
    assert store.get_for_owner(request_id, requested_by="other-owner") is None
    assert store.get_active_for_owner(requested_by="owner").request_id == request_id
    assert any("requested_by = %s" in query for query in state["queries"])
    assert "status IN ('queued', 'downloading', 'verifying')" in state["queries"][-1]
    row["status"] = "failed"
    assert store.get_active_for_owner(requested_by="owner") is None
    assert (
        store.get_latest_failed_for_owner(requested_by="owner").request_id == request_id
    )
    assert store.get_latest_failed_for_owner(requested_by="other-owner") is None
    assert "status = 'failed'" in state["queries"][-1]
    assert "requested_by = %s" in state["queries"][-1]


def test_claim_uses_one_atomic_skip_locked_lease():
    now = datetime.now(timezone.utc)
    token_id = uuid4()
    state = {"queries": []}
    row = {
        "request_id": uuid4(),
        "instance_id": "gpu",
        "model_filename": "model.gguf",
        "model_url": "https://huggingface.co/org/repo/model.gguf",
        "model_sha256": "a" * 64,
        "requested_by": "owner",
        "status": "downloading",
        "public_error": None,
        "attempts": 1,
        "created_at": now,
        "updated_at": now,
        "lease_token": token_id,
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, _parameters=()):
            state["queries"].append(query)

        def fetchone(self):
            return row

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    claimed = store.claim()

    assert claimed.request_id == row["request_id"]
    assert claimed.lease_token == token_id
    claim_query = state["queries"][1]
    assert "FOR UPDATE SKIP LOCKED" in claim_query
    assert "lease_until + (LEAST(120, 15 * POWER" in claim_query
    assert f"attempts < {MODEL_DOWNLOAD_MAX_ATTEMPTS}" in claim_query
    assert "status = 'downloading'" in claim_query
    assert "SET status = 'failed'" in state["queries"][0]
    assert "attempts >= 5" in state["queries"][0]
    assert MODEL_DOWNLOAD_RETRY_BASE_SECONDS == 15
    assert MODEL_DOWNLOAD_RETRY_MAX_SECONDS == 120


def test_submit_creates_global_request_without_instance_or_config_mutation():
    now = datetime.now(timezone.utc)
    request_id = uuid4()
    state = {"queries": [], "parameters": []}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["queries"].append(query)
            state["parameters"].append(parameters)

        def fetchone(self):
            if (
                "WHERE status IN ('queued', 'downloading', 'verifying')"
                in state["queries"][-1]
            ):
                return None
            return {
                "request_id": request_id,
                "model_filename": "model.gguf",
                "model_url": "https://huggingface.co/org/repo/model.gguf",
                "model_sha256": "a" * 64,
                "requested_by": "owner",
                "status": "queued",
                "public_error": None,
                "attempts": 0,
                "created_at": now,
                "updated_at": now,
            }

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    request = store.submit(
        model_filename="model.gguf",
        model_url="https://huggingface.co/org/repo/model.gguf",
        model_sha256="a" * 64,
        requested_by="owner",
    )

    assert request.request_id == request_id
    assert not hasattr(request, "instance_id")
    assert "SET status = 'failed'" in state["queries"][0]
    assert "attempts >= 5" in state["queries"][0]
    assert "FOR UPDATE" in state["queries"][1]
    assert "instance_id" in state["queries"][2]
    assert "NULL" in state["queries"][2]
    assert all("inference_instance_config" not in query for query in state["queries"])
    assert all(
        "inference_model_rollout_outbox" not in query for query in state["queries"]
    )


def test_submit_rejects_when_a_shared_download_is_already_active():
    queries = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, _parameters=()):
            queries.append(query)

        def fetchone(self):
            return {"request_id": uuid4()}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    with pytest.raises(ValueError, match="shared model download is already active"):
        store.submit(
            model_filename="model.gguf",
            model_url="https://huggingface.co/org/repo/model.gguf",
            model_sha256="a" * 64,
            requested_by="owner",
        )

    assert len(queries) == 2
    assert queries[1].startswith("SELECT request_id")


def test_owner_status_recovers_exhausted_worker_lease_and_releases_active_slot():
    now = datetime.now(timezone.utc)
    request_id = uuid4()
    state = {"queries": [], "parameters": []}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, parameters=()):
            state["queries"].append(query)
            state["parameters"].append(parameters)

        def fetchone(self):
            query = state["queries"][-1]
            parameters = state["parameters"][-1]
            if "requested_by = %s" not in query or parameters[-1] != "owner":
                return None
            if "status IN ('queued', 'downloading', 'verifying')" in query:
                return None
            if "status = 'failed'" in query:
                return {
                    "request_id": request_id,
                    "model_filename": "model.gguf",
                    "model_url": "https://huggingface.co/org/repo/model.gguf",
                    "model_sha256": "a" * 64,
                    "requested_by": "owner",
                    "status": "failed",
                    "public_error": PUBLIC_FAILURES["worker_crashed"],
                    "attempts": MODEL_DOWNLOAD_MAX_ATTEMPTS,
                    "created_at": now,
                    "updated_at": now,
                }
            return None

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    active_request = store.get_active_for_owner(requested_by="owner")
    request = store.get_latest_failed_for_owner(requested_by="owner")

    recovery_query = state["queries"][0]
    assert active_request is None
    assert request.status == "failed"
    assert request.public_error == PUBLIC_FAILURES["worker_crashed"]
    assert "lease_until <= now()" in recovery_query
    assert "lease_token = NULL, lease_until = NULL" in recovery_query
    assert "attempts >= 5" in recovery_query
    assert PUBLIC_FAILURES["worker_crashed"] in state["parameters"][0]
    assert "status IN ('queued', 'downloading', 'verifying')" in state["queries"][1]
    assert "status = 'failed'" in state["queries"][3]
    assert "requested_by = %s" in state["queries"][3]


def test_nonterminal_transition_and_completion_only_update_download_request():
    queries = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, _parameters=()):
            queries.append(query)

        def fetchone(self):
            return {
                "instance_id": "gpu",
                "model_filename": "model.gguf",
                "config_version": 3,
            }

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    request_id = uuid4()
    lease_token = uuid4()

    store.mark_verifying(request_id, lease_token)
    store.complete(request_id, lease_token)
    verifying_query, ready_query = queries

    assert "lease_token = NULL" not in verifying_query
    assert "lease_until = NULL" not in verifying_query
    assert "lease_token = NULL" in ready_query
    assert "lease_until = NULL" in ready_query
    assert all("inference_instance_config" not in query for query in queries)
    assert all("inference_model_rollout_outbox" not in query for query in queries)


def test_rollout_claim_is_version_qualified_and_uses_an_idempotent_lease():
    now = datetime.now(timezone.utc)
    event_id = uuid4()
    request_id = uuid4()
    lease_token = uuid4()
    state = {"queries": [], "fetches": 0}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, _parameters=()):
            state["queries"].append(query)

        def fetchone(self):
            state["fetches"] += 1
            if state["fetches"] == 1:
                return {
                    "event_id": event_id,
                    "instance_id": "cpu",
                    "rollout_request_id": request_id,
                    "model_filename": "cpu-model.gguf",
                    "config_version": 8,
                    "idempotency_key": f"cpu:8:{request_id}",
                }
            if state["fetches"] == 2:
                return {
                    "event_id": event_id,
                    "instance_id": "cpu",
                    "rollout_request_id": request_id,
                    "model_filename": "cpu-model.gguf",
                    "config_version": 8,
                    "idempotency_key": f"cpu:8:{request_id}",
                    "lease_token": lease_token,
                    "lease_until": now,
                    "attempts": 2,
                }
            return {"instance_id": "cpu"}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    claimed = store.claim_rollout(lease_seconds=120)

    assert claimed.instance_id == "cpu"
    assert claimed.rollout_request_id == request_id
    assert claimed.config_version == 8
    assert claimed.idempotency_key == f"cpu:8:{request_id}"
    assert claimed.lease_token == lease_token
    assert "config.version = event.config_version" in state["queries"][0]
    assert "config.rollout_request_id = event.rollout_request_id" in state["queries"][1]
    assert "FOR UPDATE OF event SKIP LOCKED" in state["queries"][1]
    assert "rollout_status = 'rolling_out'" in state["queries"][3]


def test_rollout_acknowledgment_replay_is_idempotent():
    event_id = uuid4()
    lease_token = uuid4()

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, *_args, **_kwargs):
            return None

        def fetchone(self):
            return {
                "event_id": event_id,
                "rollout_request_id": uuid4(),
                "instance_id": "gpu",
                "model_filename": "gpu-model.gguf",
                "config_version": 3,
                "status": "succeeded",
                "lease_token": lease_token,
                "lease_until": None,
                "lease_active": None,
            }

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )

    assert (
        store.acknowledge_rollout(event_id, lease_token, outcome="succeeded")
        == "succeeded"
    )


def test_rollout_claim_rejects_too_long_lease():
    store = PostgresModelDownloadStore("postgresql://unused")

    with pytest.raises(ValueError, match="between 30 and 900"):
        store.claim_rollout(lease_seconds=901)


def test_download_failure_updates_only_the_shared_request():
    queries = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query, _parameters=()):
            queries.append(query)

        def fetchone(self):
            return {"instance_id": "gpu"}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def cursor(self):
            return Cursor()

    store = PostgresModelDownloadStore(
        "postgresql://test", connection_factory=lambda *_args, **_kwargs: Connection()
    )
    store.fail(uuid4(), uuid4(), code="download_failed")

    assert "status IN ('downloading', 'verifying')" in queries[0]
    assert len(queries) == 1
    assert "inference_instance_config" not in queries[0]
