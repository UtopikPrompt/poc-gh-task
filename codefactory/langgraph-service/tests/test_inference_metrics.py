import time

import httpx

from langgraph_service.inference_metrics import PrometheusInferenceMetrics


def test_missing_prometheus_configuration_returns_unavailable_without_fetching():
    metrics = PrometheusInferenceMetrics(None)
    result = metrics.get_metrics(
        {"gpu": 2, "cpu": 0, "gpu-secondary": 2, "cpu-secondary": 0}
    )

    assert [item["instance_id"] for item in result["instances"]] == [
        "gpu",
        "cpu",
        "gpu-secondary",
        "cpu-secondary",
    ]
    assert all(
        metric["status"] == "unavailable" and metric["value"] is None
        for instance in result["instances"]
        for name, metric in instance.items()
        if name.endswith(("percent", "bytes"))
    )
    assert all("sampled_at" not in instance for instance in result["instances"])
    assert all(
        "cpu_utilization_percent" not in instance
        and "gpu_utilization_percent" not in instance
        for instance in result["instances"]
    )


def test_prometheus_values_are_reported_with_per_sample_freshness():
    now = time.time()
    queries = []

    def respond(request):
        query = request.url.params["query"]
        queries.append(query)
        if "container_memory_working_set_bytes" in query:
            value = "1073741824"
        elif "DCGM_FI_DEV_FB_USED" in query and "FB_FREE" in query:
            value = "8589934592"
        else:
            value = "4294967296"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"result": [{"value": [now, value]}]},
            },
        )

    metrics = PrometheusInferenceMetrics(
        "http://prometheus:9090",
        transport=httpx.MockTransport(respond),
        clock=lambda: now,
    )
    result = metrics.get_metrics(
        {
            "ab234567cd": 2,
            "cpu": 0,
            "gpu-secondary": 2,
            "cpu-secondary": 0,
        }
    )
    gpu, cpu, secondary_gpu, secondary_cpu = result["instances"]

    assert gpu["ram_used_bytes"] == {"value": 1073741824.0, "status": "available"}
    assert gpu["vram_used_bytes"]["value"] == 4294967296.0
    assert gpu["instance_id"] == "ab234567cd"
    assert gpu["vram_total_bytes"]["value"] == 8589934592.0
    assert cpu["ram_used_bytes"]["value"] == 1073741824.0
    assert cpu["vram_total_bytes"] == {"value": None, "status": "unavailable"}
    assert secondary_gpu["vram_used_bytes"]["value"] == 4294967296.0
    assert secondary_cpu["vram_total_bytes"]["status"] == "unavailable"
    assert len(queries) == 8
    assert all('pod=~"llama-cpp-server-.+"' in query for query in queries)
    assert all('inference_instance="ab234567cd"' in query for query in queries[:3])
    assert all('inference_instance="cpu"' in query for query in queries[3:4])
    assert all('inference_instance="gpu-secondary"' in query for query in queries[4:7])
    assert all('inference_instance="cpu-secondary"' in query for query in queries[7:])
    assert all("container_cpu_usage_seconds_total" not in query for query in queries)
    assert any("container_memory_working_set_bytes" in query for query in queries)
    assert all("DCGM_FI_DEV_GPU_UTIL" not in query for query in queries)
    assert any("DCGM_FI_DEV_FB_USED" in query for query in queries)
    assert any("DCGM_FI_DEV_FB_FREE" in query for query in queries)


def test_old_prometheus_samples_are_labeled_stale():
    old = time.time() - 600
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"result": [{"value": [old, "10"]}]},
            },
        )
    )
    metrics = PrometheusInferenceMetrics(
        "http://prometheus:9090", transport=transport, clock=lambda: old + 600
    )

    result = metrics.get_metrics({"gpu": 2})

    assert result["instances"][0]["ram_used_bytes"] == {
        "value": 10.0,
        "status": "stale",
    }
