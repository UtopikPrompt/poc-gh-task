import json
from uuid import uuid4

import httpx
import pytest

from langgraph_service.inference_config import inference_service_url
from langgraph_service.model_rollout_reconciler import (
    InferenceTransientError,
    ModelRolloutReconciler,
    _deployment_name,
)


def _event(**overrides):
    request_id = str(uuid4())
    event = {
        "event_id": str(uuid4()),
        "instance_id": "gpu",
        "rollout_request_id": request_id,
        "model_filename": "approved.gguf",
        "config_version": 7,
        "idempotency_key": f"gpu:7:{request_id}",
        "lease_token": str(uuid4()),
    }
    event.update(overrides)
    return event


def _deployment(*, generation=2, observed=2, updated=1, available=1, args=None):
    return {
        "metadata": {"generation": generation},
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {"annotations": {}},
                "spec": {
                    "containers": [
                        {
                            "name": "llama-server",
                            "args": args or ["--verbose", "-m", "/models/old.gguf"],
                        }
                    ]
                },
            },
        },
        "status": {
            "observedGeneration": observed,
            "replicas": 1,
            "updatedReplicas": updated,
            "availableReplicas": available,
        },
    }


def _reconciler(service_transport, kubernetes_transport, **kwargs):
    settings = {
        "poll_seconds": 0.001,
        "rollout_timeout_seconds": 1,
        "lease_seconds": 30,
    }
    settings.update(kwargs)
    return ModelRolloutReconciler(
        service_client=httpx.Client(
            base_url="http://langgraph", transport=service_transport
        ),
        kubernetes_client=httpx.Client(
            base_url="https://kubernetes", transport=kubernetes_transport
        ),
        **settings,
    )


def test_custom_instance_uses_consistent_workload_and_runtime_service_name():
    instance_id = "gpu-custom-instance"
    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(lambda _request: httpx.Response(200)),
    )
    workload_name = _deployment_name(instance_id)

    assert workload_name == "llama-cpp-server-gpu-custom-instance"
    assert reconciler._deployment_url(instance_id).endswith(
        f"/deployments/{workload_name}"
    )
    assert inference_service_url(instance_id, 1) == (
        f"http://{workload_name}.inference.svc.cluster.local:8080"
    )


def _workload_event(
    operation="ensure",
    instance_id="gpu-secondary",
    gpu_count=2,
    cpu_enabled=True,
    threads=3,
):
    return {
        "event_id": str(uuid4()),
        "instance_id": instance_id,
        "gpu_count": gpu_count,
        "cpu_enabled": cpu_enabled,
        "operation": operation,
        "model_filename": "approved.gguf",
        "memory_request_gib": 8,
        "context_size": 4096 if gpu_count == 0 else 8192,
        "threads": threads if cpu_enabled else None,
        "lease_token": str(uuid4()),
        "attempts": 1,
    }


def _write_templates(directory):
    directory.mkdir()
    template = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: llama-cpp-server
  labels:
    app.kubernetes.io/name: llama-cpp-server
    app.kubernetes.io/part-of: inference-serving
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: llama-cpp-server
  template:
    metadata:
      labels:
        app.kubernetes.io/name: llama-cpp-server
        app.kubernetes.io/part-of: inference-serving
    spec:
      containers:
      - name: llama-server
        args:
        - --model
        - /models/model.gguf
        - --device
        - "CUDA0,CUDA1"
        - --tensor-split
        - "1,1"
        resources:
            requests:
                nvidia.com/gpu: "2"
            limits:
                nvidia.com/gpu: "2"
        ports:
        - name: http
          containerPort: 8080
"""
    for profile in ("gpu", "cpu"):
        (directory / f"{profile}-deployment.yaml").write_text(template)


def _owned_workload(instance_id="gpu-secondary"):
    name = f"llama-cpp-server-{instance_id}"
    labels = {
        "app.kubernetes.io/name": name,
        "app.kubernetes.io/part-of": "inference-serving",
        "codefactory.io/managed-inference-workload": "true",
        "codefactory.io/inference-instance": instance_id,
    }
    return {
        "metadata": {"name": name, "labels": labels, "generation": 1},
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "containers": [
                        {
                            "name": "llama-server",
                            "args": ["--model", "/models/approved.gguf"],
                        }
                    ]
                },
            },
        },
        "status": {
            "observedGeneration": 1,
            "updatedReplicas": 1,
            "availableReplicas": 1,
        },
    }


def test_reconciler_patches_only_the_mapped_deployment_and_acks_ready():
    event = _event()
    requests = []
    patched = None

    def kubernetes(request):
        nonlocal patched
        requests.append(request)
        if request.method == "PATCH":
            patched = request.read()
            return httpx.Response(200, json=_deployment(generation=3, observed=2))
        if patched is not None:
            current = _deployment(
                generation=3,
                observed=3,
                args=["--verbose", "--model", "/models/approved.gguf"],
            )
            current["spec"]["template"]["metadata"]["annotations"] = {
                "codefactory.io/model-rollout-idempotency-key": event["idempotency_key"]
            }
            return httpx.Response(
                200,
                json=current,
            )
        return httpx.Response(200, json=_deployment())

    acknowledgments = []

    def service(request):
        acknowledgments.append((request.url.path, request.read()))
        return httpx.Response(
            200,
            json={"event_id": event["event_id"], "status": "succeeded"},
        )

    reconciler = _reconciler(
        httpx.MockTransport(service), httpx.MockTransport(kubernetes)
    )

    assert reconciler.process(event) == "succeeded"
    assert all(request.url.path.endswith("/llama-cpp-server") for request in requests)
    assert len([request for request in requests if request.method == "PATCH"]) == 1
    assert b"/models/approved.gguf" in patched
    assert b"gpu:7:" in patched
    assert acknowledgments[0][0].endswith(f"/{event['event_id']}/ack")
    assert b'"outcome":"succeeded"' in acknowledgments[0][1]


def test_workload_lifecycle_accepts_large_context_events(monkeypatch):
    ensured = []
    deleted = []
    reconciler = _reconciler(
        httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"status": "succeeded"})
        ),
        httpx.MockTransport(lambda _request: httpx.Response(404)),
    )
    monkeypatch.setattr(
        reconciler, "_ensure_workload", lambda *args: ensured.append(args)
    )
    monkeypatch.setattr(
        reconciler, "_delete_workload", lambda instance_id: deleted.append(instance_id)
    )

    delete_event = _workload_event(
        operation="delete",
        instance_id="gpu-1-ctx-16384-ornith-1-5-35b-q4-k-m",
    )
    delete_event["context_size"] = 16384
    ensure_event = _workload_event(
        operation="ensure",
        instance_id="gpu-2-ctx-16384-ornith-1-5-35b-q4-k-m",
    )
    ensure_event["context_size"] = 16384

    assert reconciler.process_workload(delete_event) == "succeeded"
    assert reconciler.process_workload(ensure_event) == "succeeded"
    assert deleted == [delete_event["instance_id"]]
    assert ensured == [
        (
            ensure_event["instance_id"],
            "approved.gguf",
            2,
            True,
            8,
            16384,
            3,
        )
    ]


def test_unsafe_filename_is_failed_without_kubernetes_access():
    event = _event(model_filename="../outside.gguf")
    acknowledgments = []
    service = httpx.MockTransport(
        lambda request: (
            acknowledgments.append(request.read())
            or httpx.Response(
                200,
                json={"event_id": event["event_id"], "status": "failed"},
            )
        )
    )
    kubernetes = httpx.MockTransport(
        lambda _request: (_ for _ in ()).throw(AssertionError("unexpected API access"))
    )

    result = _reconciler(service, kubernetes).process(event)

    assert result == "failed"
    assert b'"outcome":"failed"' in acknowledgments[0]


def test_reconciler_targets_secondary_gpu_deployment():
    event = _event(instance_id="gpu-secondary")
    event["idempotency_key"] = (
        f"gpu-secondary:{event['config_version']}:{event['rollout_request_id']}"
    )
    paths = []

    def kubernetes(request):
        paths.append(request.url.path)
        if request.method == "PATCH":
            return httpx.Response(200, json=_deployment(generation=3, observed=2))
        current = _deployment(
            generation=3,
            observed=3,
            args=["--verbose", "--model", "/models/approved.gguf"],
        )
        current["spec"]["template"]["metadata"]["annotations"] = {
            "codefactory.io/model-rollout-idempotency-key": event["idempotency_key"]
        }
        return httpx.Response(200, json=current)

    service = httpx.MockTransport(
        lambda _request: httpx.Response(
            200, json={"event_id": event["event_id"], "status": "succeeded"}
        )
    )

    result = _reconciler(service, httpx.MockTransport(kubernetes)).process(event)

    assert result == "succeeded"
    assert paths
    assert all(
        path.endswith("/deployments/llama-cpp-server-gpu-secondary") for path in paths
    )


def test_reconciler_fails_ack_when_deployment_does_not_converge():
    event = _event(instance_id="cpu", idempotency_key=None)
    event["idempotency_key"] = f"cpu:7:{event['rollout_request_id']}"
    acknowledgments = []
    deployment_paths = []

    def service(request):
        acknowledgments.append(request.read())
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "failed"}
        )

    def kubernetes(request):
        deployment_paths.append(request.url.path)
        if request.method == "PATCH":
            return httpx.Response(200, json=_deployment(generation=3))
        return httpx.Response(
            200,
            json=_deployment(
                generation=3,
                observed=2,
                updated=0,
                available=0,
                args=["--verbose", "--model", "/models/approved.gguf"],
            ),
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(kubernetes),
        rollout_timeout_seconds=0.01,
    )

    assert reconciler.process(event) == "failed"
    assert deployment_paths
    assert all(
        path == "/apis/apps/v1/namespaces/inference/deployments/llama-cpp-server-cpu"
        for path in deployment_paths
    )
    assert b'"outcome":"failed"' in acknowledgments[0]


def test_workload_create_waits_for_deployment_rollout_convergence(tmp_path):
    event = _workload_event()
    event["instance_id"] = "ab234567cd"
    event["context_size"] = 16384
    templates = tmp_path / "templates"
    _write_templates(templates)
    resources = {}
    requests = []
    deployment_gets = 0

    def kubernetes(request):
        nonlocal deployment_gets
        requests.append(request)
        path = request.url.path
        if request.method == "GET":
            resource = resources.get(path)
            if resource and resource.get("kind") == "Deployment":
                deployment_gets += 1
                resource["status"]["replicas"] = 2 if deployment_gets == 1 else 1
            return (
                httpx.Response(200, json=resource) if resource else httpx.Response(404)
            )
        if request.method == "POST":
            resource = json.loads(request.read())
            resource.setdefault("metadata", {})["generation"] = 1
            if resource["kind"] == "Deployment":
                resource["status"] = {
                    "observedGeneration": 1,
                    "replicas": 2,
                    "updatedReplicas": 1,
                    "availableReplicas": 1,
                }
            name = resource["metadata"]["name"]
            kind = "deployments" if resource["kind"] == "Deployment" else "services"
            group = "/apis/apps/v1" if kind == "deployments" else "/api/v1"
            resources[f"{group}/namespaces/inference/{kind}/{name}"] = resource
            return httpx.Response(201, json=resource)
        raise AssertionError(f"unexpected Kubernetes method: {request.method}")

    acknowledgments = []

    def service(request):
        acknowledgments.append((request.url.path, request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "succeeded"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(kubernetes),
        template_directory=templates,
    )

    assert reconciler.process_workload(event) == "succeeded"
    assert deployment_gets == 2
    created = resources[
        "/apis/apps/v1/namespaces/inference/deployments/llama-cpp-server-ab234567cd"
    ]
    assert (
        created["metadata"]["labels"]["codefactory.io/inference-instance"]
        == "ab234567cd"
    )
    assert created["spec"]["template"]["spec"]["containers"][0]["args"] == [
        "--model",
        "/models/approved.gguf",
        "--device",
        "CUDA0,CUDA1",
        "--tensor-split",
        "1,1",
        "--ctx-size",
        "16384",
        "--threads",
        "3",
    ]
    service = resources[
        "/api/v1/namespaces/inference/services/llama-cpp-server-ab234567cd"
    ]
    assert service["spec"]["selector"] == {
        "app.kubernetes.io/name": "llama-cpp-server-ab234567cd"
    }
    assert service["spec"]["ports"][0]["port"] == 8080
    assert any(
        request.method == "POST" and "/services" in request.url.path
        for request in requests
    )
    assert acknowledgments[0][0].endswith(f"/{event['event_id']}/ack")
    assert b'"outcome":"succeeded"' in acknowledgments[0][1]


def test_context_memory_startup_failure_is_acknowledged_with_safe_category(tmp_path):
    event = _workload_event()
    templates = tmp_path / "templates"
    _write_templates(templates)
    resources = {}
    acknowledgments = []

    def kubernetes(request):
        path = request.url.path
        if request.method == "GET" and path.endswith("/pods"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "metadata": {
                                "name": "llama-cpp-server-gpu-secondary-abc",
                                "labels": {
                                    "codefactory.io/inference-instance": "gpu-secondary"
                                },
                            },
                            "status": {
                                "phase": "Failed",
                                "containerStatuses": [
                                    {
                                        "name": "llama-server",
                                        "state": {
                                            "terminated": {"reason": "OOMKilled"}
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        if request.method == "GET":
            resource = resources.get(path)
            if resource and resource.get("kind") == "Deployment":
                resource["status"] = {
                    "observedGeneration": 1,
                    "replicas": 1,
                    "updatedReplicas": 0,
                    "availableReplicas": 0,
                }
            return (
                httpx.Response(200, json=resource) if resource else httpx.Response(404)
            )
        if request.method == "POST":
            resource = json.loads(request.read())
            resource.setdefault("metadata", {})["generation"] = 1
            if resource["kind"] == "Deployment":
                resource["status"] = {"observedGeneration": 1}
                group, kind = "/apis/apps/v1", "deployments"
            else:
                group, kind = "/api/v1", "services"
            resources[
                f"{group}/namespaces/inference/{kind}/{resource['metadata']['name']}"
            ] = resource
            return httpx.Response(201, json=resource)
        raise AssertionError(f"unexpected Kubernetes method: {request.method}")

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(kubernetes),
        template_directory=templates,
    )

    assert reconciler.process_workload(event) == "retrying"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "context_memory",
        }
    ]


def test_runtime_allocation_logs_are_classified_without_returning_raw_text():
    requested = []

    def kubernetes(request):
        requested.append(request.url.path)
        if request.url.path.endswith("/pods"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "metadata": {
                                "name": "llama-cpp-server-gpu-secondary-abc",
                                "labels": {
                                    "codefactory.io/inference-instance": "gpu-secondary"
                                },
                            },
                            "status": {"phase": "Failed"},
                        }
                    ]
                },
            )
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(
            200, text="failed to allocate context buffer; private-marker"
        )

    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(kubernetes),
    )

    assert reconciler._has_runtime_memory_failure("gpu-secondary") is True
    assert any(path.endswith("/log") for path in requested)
    assert "private-marker" not in str(requested)


def test_gpu_only_workload_omits_cpu_thread_argument(tmp_path):
    templates = tmp_path / "templates"
    _write_templates(templates)
    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        template_directory=templates,
    )

    deployment = reconciler._load_template(
        "gpu-only",
        "approved.gguf",
        gpu_count=1,
        cpu_enabled=False,
        memory_request_gib=12,
        context_size=8192,
        threads=None,
    )
    args = deployment["spec"]["template"]["spec"]["containers"][0]["args"]

    assert args[args.index("--device") + 1] == "CUDA0"
    assert "--tensor-split" not in args
    assert "--threads" not in args
    resources = deployment["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert resources["requests"]["memory"] == "56Gi"
    assert "memory" not in resources["limits"]


def test_mixed_gpu_cpu_workload_uses_configured_memory_request(tmp_path):
    templates = tmp_path / "templates"
    _write_templates(templates)
    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        template_directory=templates,
    )

    deployment = reconciler._load_template(
        "gpu-cpu",
        "approved.gguf",
        gpu_count=1,
        cpu_enabled=True,
        memory_request_gib=12,
        context_size=8192,
        threads=3,
    )

    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["requests"]["memory"] == "12Gi"
    assert "--threads" in container["args"]


def test_cpu_only_threads_become_request_without_cpu_limit(tmp_path):
    templates = tmp_path / "templates"
    _write_templates(templates)
    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        template_directory=templates,
    )

    deployment = reconciler._load_template(
        "cpu-large-request",
        "approved.gguf",
        gpu_count=0,
        cpu_enabled=True,
        memory_request_gib=12,
        context_size=8192,
        threads=16,
    )

    resources = deployment["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert resources["requests"] == {"memory": "12Gi", "cpu": "16"}
    assert "cpu" not in resources["limits"]
    assert "memory" not in resources["limits"]
    assert "nvidia.com/gpu" not in resources["requests"]
    assert "nvidia.com/gpu" not in resources["limits"]


def test_unschedulable_cpu_pod_condition_is_detected():
    def kubernetes(request):
        assert request.url.path.endswith("/pods")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "metadata": {
                            "labels": {
                                "codefactory.io/inference-instance": "cpu-large-request"
                            }
                        },
                        "status": {
                            "conditions": [
                                {
                                    "type": "PodScheduled",
                                    "status": "False",
                                    "reason": "Unschedulable",
                                    "message": "0/1 nodes are available: 1 Insufficient cpu.",
                                }
                            ]
                        },
                    }
                ]
            },
        )

    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(kubernetes),
    )

    assert reconciler._has_insufficient_cpu_failure("cpu-large-request") is True


def test_unschedulable_memory_pod_condition_is_detected():
    def kubernetes(request):
        assert request.url.path.endswith("/pods")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "metadata": {
                            "labels": {
                                "codefactory.io/inference-instance": "cpu-large-request"
                            }
                        },
                        "status": {
                            "conditions": [
                                {
                                    "type": "PodScheduled",
                                    "status": "False",
                                    "reason": "Unschedulable",
                                    "message": "0/1 nodes are available: 1 Insufficient memory.",
                                }
                            ]
                        },
                    }
                ]
            },
        )

    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(kubernetes),
    )

    assert reconciler._has_insufficient_memory_failure("cpu-large-request") is True


def test_insufficient_cpu_failure_is_acknowledged_as_safe_category():
    event = _workload_event(gpu_count=0, cpu_enabled=True, threads=16)
    acknowledgments = []

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(lambda _request: httpx.Response(404)),
    )

    def fail_workload(*_args):
        from langgraph_service.model_rollout_reconciler import (
            InferenceInsufficientCPUError,
        )

        raise InferenceInsufficientCPUError("scheduler detail is not forwarded")

    reconciler._ensure_workload = fail_workload

    assert reconciler.process_workload(event) == "retrying"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "insufficient_cpu",
        }
    ]


def test_insufficient_gpu_failure_is_detected_and_acknowledged_for_retry():
    event = _workload_event(gpu_count=2, cpu_enabled=False, threads=None)
    acknowledgments = []

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    def kubernetes(request):
        if request.url.path.endswith("/pods"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "metadata": {
                                "labels": {
                                    "codefactory.io/inference-instance": event[
                                        "instance_id"
                                    ]
                                }
                            },
                            "status": {
                                "conditions": [
                                    {
                                        "type": "PodScheduled",
                                        "status": "False",
                                        "reason": "Unschedulable",
                                        "message": "0/2 nodes: Insufficient nvidia.com/gpu",
                                    }
                                ]
                            },
                        }
                    ]
                },
            )
        return httpx.Response(404)

    reconciler = _reconciler(
        httpx.MockTransport(service), httpx.MockTransport(kubernetes)
    )

    assert reconciler._has_insufficient_gpu_failure(event["instance_id"]) is True

    def fail_workload(*_args):
        from langgraph_service.model_rollout_reconciler import (
            InferenceInsufficientGPUError,
        )

        raise InferenceInsufficientGPUError("scheduler detail is not forwarded")

    reconciler._ensure_workload = fail_workload
    assert reconciler.process_workload(event) == "retrying"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "insufficient_gpu",
        }
    ]


def test_transient_kubernetes_transport_failure_is_acknowledged_for_retry():
    event = _workload_event()
    acknowledgments = []

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(lambda _request: httpx.Response(404)),
    )

    def fail_workload(*_args):
        raise httpx.ConnectError("internal address and credentials must not escape")

    reconciler._ensure_workload = fail_workload

    assert reconciler.process_workload(event) == "retrying"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "transient",
        }
    ]


def test_workload_deletion_deadline_is_a_transient_failure():
    times = iter((0, 2))

    def kubernetes(request):
        if request.method == "DELETE":
            return httpx.Response(200)
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "labels": {
                        "codefactory.io/managed-inference-workload": "true",
                        "codefactory.io/inference-instance": "gpu-secondary",
                    }
                }
            },
        )

    reconciler = _reconciler(
        httpx.MockTransport(lambda _request: httpx.Response(200)),
        httpx.MockTransport(kubernetes),
        monotonic=lambda: next(times),
    )

    with pytest.raises(InferenceTransientError, match="deletion timed out"):
        reconciler._delete_workload("gpu-secondary")


def test_invalid_workload_configuration_is_acknowledged_as_terminal():
    event = _workload_event()
    event["context_size"] = 131073
    acknowledgments = []

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "failed"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(lambda _request: httpx.Response(404)),
    )

    assert reconciler.process_workload(event) == "failed"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "invalid_configuration",
        }
    ]


def test_insufficient_memory_failure_is_acknowledged_as_safe_category():
    event = _workload_event(gpu_count=0, cpu_enabled=True, threads=2)
    acknowledgments = []

    def service(request):
        acknowledgments.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    reconciler = _reconciler(
        httpx.MockTransport(service),
        httpx.MockTransport(lambda _request: httpx.Response(404)),
    )

    def fail_workload(*_args):
        from langgraph_service.model_rollout_reconciler import (
            InferenceInsufficientMemoryError,
        )

        raise InferenceInsufficientMemoryError("scheduler detail is not forwarded")

    reconciler._ensure_workload = fail_workload

    assert reconciler.process_workload(event) == "retrying"
    assert acknowledgments == [
        {
            "lease_token": event["lease_token"],
            "outcome": "failed",
            "failure_reason": "insufficient_memory",
        }
    ]


def test_workload_delete_removes_only_controller_owned_resources():
    event = _workload_event(operation="delete")
    deployment = _owned_workload()
    name = deployment["metadata"]["name"]
    deployment_url = f"/apis/apps/v1/namespaces/inference/deployments/{name}"
    service_url = f"/api/v1/namespaces/inference/services/{name}"
    service = {
        "metadata": {
            "name": name,
            "labels": deployment["metadata"]["labels"],
        }
    }
    resources = {deployment_url: deployment, service_url: service}
    deleted = []

    def kubernetes(request):
        path = request.url.path
        if request.method == "GET":
            return (
                httpx.Response(200, json=resources[path])
                if path in resources
                else httpx.Response(404)
            )
        if request.method == "DELETE":
            deleted.append(path)
            resources.pop(path, None)
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected Kubernetes method: {request.method}")

    service_transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"event_id": event["event_id"], "status": "succeeded"}
        )
    )
    reconciler = _reconciler(service_transport, httpx.MockTransport(kubernetes))

    assert reconciler.process_workload(event) == "succeeded"
    assert deleted == [service_url, deployment_url]
    assert not resources


def test_workload_delete_refuses_unowned_secondary_resources():
    event = _workload_event(operation="delete")
    resource = _owned_workload()
    resource["metadata"]["labels"].pop("codefactory.io/managed-inference-workload")
    acknowledgments = []

    def kubernetes(request):
        return httpx.Response(200, json=resource)

    def service(request):
        acknowledgments.append(request.read())
        return httpx.Response(
            200, json={"event_id": event["event_id"], "status": "retrying"}
        )

    result = _reconciler(
        httpx.MockTransport(service), httpx.MockTransport(kubernetes)
    ).process_workload(event)

    assert result == "retrying"
    assert b'"outcome":"failed"' in acknowledgments[0]


def test_workload_ensure_adopts_only_known_default_resources(tmp_path):
    event = _workload_event(instance_id="gpu")
    templates = tmp_path / "templates"
    _write_templates(templates)
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "llama-cpp-server",
            "labels": {"app.kubernetes.io/part-of": "inference-serving"},
            "generation": 1,
        },
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {
                    "labels": {"app.kubernetes.io/part-of": "inference-serving"}
                },
                "spec": {
                    "containers": [
                        {
                            "name": "llama-server",
                            "args": ["--model", "/models/approved.gguf"],
                        }
                    ]
                },
            },
        },
        "status": {
            "observedGeneration": 1,
            "replicas": 1,
            "updatedReplicas": 1,
            "availableReplicas": 1,
        },
    }
    service = {
        "metadata": {
            "name": "llama-cpp-server",
            "labels": {"app.kubernetes.io/part-of": "inference-serving"},
        }
    }
    resources = {
        "/apis/apps/v1/namespaces/inference/deployments/llama-cpp-server": deployment,
        "/api/v1/namespaces/inference/services/llama-cpp-server": service,
    }
    patches = []

    def kubernetes(request):
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(200, json=resources[path])
        if request.method == "PATCH":
            patch = json.loads(request.read())
            patches.append((path, patch))
            current = resources[path]
            if path.endswith("/deployments/llama-cpp-server"):
                current["metadata"].setdefault("labels", {}).update(
                    patch["metadata"]["labels"]
                )
                current["spec"]["template"]["metadata"].setdefault("labels", {}).update(
                    patch["spec"]["template"]["metadata"]["labels"]
                )
                current["metadata"]["generation"] = 2
                current["status"]["observedGeneration"] = 2
            else:
                current["metadata"].setdefault("labels", {}).update(
                    patch["metadata"]["labels"]
                )
            return httpx.Response(200, json=current)
        raise AssertionError(f"unexpected Kubernetes method: {request.method}")

    service_transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200, json={"event_id": event["event_id"], "status": "succeeded"}
        )
    )
    reconciler = _reconciler(
        service_transport,
        httpx.MockTransport(kubernetes),
        template_directory=templates,
    )

    assert reconciler.process_workload(event) == "succeeded"
    assert len(patches) == 2
    deployment_patch = next(
        patch
        for path, patch in patches
        if path.endswith("/deployments/llama-cpp-server")
    )
    assert deployment_patch["spec"]["template"]["spec"]["containers"][0]["args"] == [
        "--model",
        "/models/approved.gguf",
        "--device",
        "CUDA0,CUDA1",
        "--tensor-split",
        "1,1",
        "--ctx-size",
        "8192",
        "--threads",
        "3",
    ]
    assert all(
        patch["metadata"]["labels"]["codefactory.io/managed-inference-workload"]
        == "true"
        for _, patch in patches
    )
