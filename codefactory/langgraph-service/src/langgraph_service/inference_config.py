"""Validated per-instance inference model configuration."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

InferenceInstance = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$",
    ),
]
NewInferenceInstanceId = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z2-7]{10}$"),
]
DownloadStatus = Literal["queued", "downloading", "verifying", "ready", "failed"]
RolloutStatus = Literal["not_requested", "pending", "rolling_out", "ready", "failed"]
WorkloadStatus = Literal["provisioning", "ready", "deleting", "failed", "deleted"]
GPU_MEMORY_REQUEST_GIB = 56


class InferenceInstanceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instance_id: InferenceInstance
    gpu_count: int = Field(strict=True, ge=0, le=32)
    cpu_enabled: bool
    model_filename: str = Field(
        min_length=6,
        max_length=205,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\.gguf$",
    )
    memory_request_gib: int = Field(default=8, strict=True, ge=1, le=128)
    context_size: int = Field(default=1024, strict=True, ge=512, le=131072)
    threads: int | None = Field(default=None, strict=True, ge=1)
    rollout_status: RolloutStatus = "not_requested"
    rollout_request_id: str | None = None
    rollout_error: str | None = None
    workload_status: WorkloadStatus = "ready"
    workload_error: str | None = None

    @model_validator(mode="before")
    @classmethod
    def use_gpu_profile_memory_request(cls, values):
        gpu_count = values.get("gpu_count") if isinstance(values, dict) else None
        cpu_enabled = values.get("cpu_enabled") if isinstance(values, dict) else None
        if isinstance(gpu_count, int) and gpu_count > 0 and cpu_enabled is False:
            values = values.copy()
            values["memory_request_gib"] = GPU_MEMORY_REQUEST_GIB
        return values

    @model_validator(mode="after")
    def validate_profile_limits(self) -> "InferenceInstanceConfig":
        if self.gpu_count == 0 and not self.cpu_enabled:
            raise ValueError("at least one compute resource must be selected")
        if self.gpu_count == 0 and self.context_size > 65536:
            raise ValueError("context size exceeds the CPU-only profile limit")
        if self.cpu_enabled != (self.threads is not None):
            raise ValueError("CPU threads must be configured only when CPU is enabled")
        if self.gpu_count > 0 and self.threads is not None and self.threads > 8:
            raise ValueError("threads exceeds the combined GPU/CPU profile limit")
        return self


def inference_service_name(instance_id: str) -> str:
    if instance_id == "gpu":
        return "llama-cpp-server"
    if instance_id == "cpu":
        return "llama-cpp-server-cpu"
    return f"llama-cpp-server-{instance_id}"


def inference_service_url(instance_id: InferenceInstance, gpu_count: int) -> str:
    port = 8080 if gpu_count > 0 else 8081
    return (
        f"http://{inference_service_name(instance_id)}.inference.svc.cluster.local:"
        f"{port}"
    )
