# Inference Model Download and Metrics Contract

## Ownership and endpoints

The LangGraph service owns configured inference rows, durable PostgreSQL download, rollout, and workload outboxes, Prometheus metric projection, and allocatable GPU inventory. It also exposes a point-in-time scheduler-memory snapshot for `k8s-node01` as informational data; create requests are not preflighted or capped against that snapshot. Kubernetes is authoritative when scheduling, and an unschedulable memory request is reported in workload status so the owner can lower it. New instance IDs are suggested as 10 lowercase Base32 characters (`a-z`, `2-7`), independently of the model, context, or resources, and remain stable as those settings change. Deployment and Service names for new IDs are deterministically derived as `llama-cpp-server-{instance_id}`. Existing persisted IDs and their Kubernetes resource names are not renamed; the legacy `gpu` and `cpu` resource names remain unchanged. The management portal is the public control boundary: model, workload, download, and rollout views are limited to a signed GitHub Organization Owner session. Writes also require same-origin HTTPS. Portal-to-service endpoints require `INTERNAL_SERVICE_TOKEN`; no browser talks directly to LangGraph, PostgreSQL, or Kubernetes.

The portal exposes:

- `GET /api/inference-instances`: owner-only desired model, workload lifecycle, and model rollout status for every configured instance.
- `GET /api/inference-capabilities`: owner-only GPU quantity choices derived from supported nodes' Kubernetes `status.allocatable`, and an informational point-in-time snapshot of integer GiB RAM available on `k8s-node01`. The snapshot subtracts scheduler-relevant requests for non-terminal Pods assigned to that node, including assigned Pending Pods and init-container/Pod overhead requests; it is not a request maximum or reservation.
- `POST /api/inference-instances`: creates a configuration and queues its Deployment and Service in the `inference` namespace. GPU quantity and CPU execution are independent; CPU and GPU can be combined. CPU-enabled requests, including GPU/CPU hybrids, accept an explicit positive integer RAM request from 1 to 128 GiB. GPU-only workloads use the fixed 56 GiB profile request and ignore any supplied RAM override. No RAM availability preflight is performed; Kubernetes scheduling determines whether the request fits. `context_size` accepts 512 through 65,536 tokens for CPU-only workloads and through 131,072 tokens for GPU-backed workloads, including hybrids. These are accepted API/profile ceilings, not guarantees that the selected model supports that native context length or that the workload fits available RAM/VRAM. Model runtime initialization and Kubernetes scheduling remain authoritative. CPU `threads` is required only when CPU is checked and is omitted from GPU-only configuration and runtime arguments.
- `DELETE /api/inference-instances/{instance_id}`: deactivates the configuration and queues deletion of its controller-owned Deployment and Service. Deletion is visible as `workload_status=deleting` until Kubernetes confirms both resources are gone. Any instance can be deleted; a compact ID can be reused after deletion reaches `deleted`.
- `GET /api/inference-models`: owner-only list of regular `.gguf` files currently present in shared model artifact storage. The list is the authoritative shared inventory, not configured filenames or download history.
- `PUT /api/inference-instances/{instance_id}` applies a filename from the current inventory to that instance, including when re-requesting a rollout for the unchanged filename; a configured filename that has gone missing remains visible but cannot be applied until an available file is selected.
- `POST /api/inference-model-downloads`: owner-only global enqueue; adds a verified GGUF to shared storage without selecting a CPU/GPU model or starting a rollout.
- `GET /api/inference-model-downloads/active`: restores only the active shared download submitted by the signed-in owner. A download submitted by a different owner is not returned, even though the worker queue and artifact storage are global.
- `GET /api/inference-model-downloads/{request_id}`: owner-only durable status for the request's original submitter. Unknown and other-owner IDs both return not-found. URL, SHA-256, transport exception text, and credentials are omitted.
- Applying a downloaded catalog file is a separate per-instance `Apply model` action. It updates that instance's desired filename and queues a durable rollout; it is not part of download submission.
- `GET /api/inference-instances` also returns separate `rollout_status`, `rollout_request_id`, and fixed `rollout_error` fields. Global download `ready` means the artifact is published; rollout `ready` means a rollout event was acknowledged.
- `workload_status` is `provisioning`, `ready`, `deleting`, `failed`, or `deleted`; errors are fixed safe text. CPU/memory/GPU scheduling shortages and Kubernetes transport errors, HTTP 408/429, and HTTP 5xx are retryable. Each event gets at most 5 claims, with delays of 30, 60, 120, and 240 seconds between acknowledged failures. Expired fifth claims are terminalized without another attempt. After exhaustion, or on invalid configuration, HTTP 4xx, or a runtime/context-memory failure, the outbox event becomes terminal `failed` and is no longer claimed. Owners can recover by deleting the failed instance, waiting for confirmed deletion, then recreating it with corrected resources/model settings or after capacity returns. Model edits and deletion are rejected while the workload is actively provisioning; a failed workload may be deleted for recovery.
- `GET /api/inference-metrics`: authenticated organization member view of RAM, VRAM, and per-field availability state.

The workflow provider's configured service URLs map to the legacy `gpu` and `cpu` instance IDs. Existing instances with those IDs continue to work and retain their Kubernetes resource names. New instances use compact generated IDs and ID-derived service names.

Equivalent bearer-authenticated service routes are specified in `contracts/openapi/langgraph-service.json`; portal routes are in `contracts/openapi/management-portal.json`.

## Available artifact inventory

`inference-model-artifact-api` runs in the `inference` namespace beside the `inference-model-artifacts` PVC. It mounts `/storage` read-only and returns filenames only; it does not fetch files, follow symlinks, expose file contents, or treat configured-but-absent names as available. Its bearer-protected `/internal/models/available` endpoint is proxied through LangGraph's internal management API, then exposed to the browser only through the portal's verified-owner route. The API reuses the dedicated `MODEL_RECONCILER_TOKEN` value, but supports only listing and has no write operation. The LangGraph and artifact API deployments must receive the same reconciler token value.

## Durable download worker

Install the LangGraph service package and run this exact process entrypoint:

```sh
model-download-worker
```

Required environment:

- `LANGGRAPH_DB_HOST`
- `LANGGRAPH_DB_PORT`
- `LANGGRAPH_DB_NAME`
- `LANGGRAPH_DB_USERNAME`
- `LANGGRAPH_DB_PASSWORD`
- `LANGGRAPH_DB_SSLMODE`
- `MODEL_DIRECTORY`: the writable artifact directory, not the PVC mount root

Optional worker controls are `MODEL_DOWNLOAD_POLL_SECONDS` (default `5`) and `MODEL_DOWNLOAD_LEASE_SECONDS` (default `120`, minimum `30`). The worker uses the same LangGraph database role/configuration as the service. It atomically claims one request with `FOR UPDATE SKIP LOCKED`; a UUID lease prevents another worker from completing or failing that claim. Expired leases are reclaimed. Only one shared-storage download can be active globally.

The worker status contract is `queued -> downloading -> verifying -> ready` or `failed`. The worker gets at most 5 claims. After an expired lease, the next claim waits 15, 30, 60, then 120 seconds of bounded exponential backoff; the delay is measured after lease expiry. An expired fifth lease is marked failed and its lease is cleared during either a claim or an owner status/submission request, releasing the global active-download slot. The owner sees a fixed actionable error directing them to check worker health and submit a new request. Migration `028_model_download_crash_recovery.sql` adds that terminal error to the allowed public status values. Only one active shared-storage request is allowed globally. Fixed public errors are used so URL parameters and transport exception details are never returned.

## Durable workload lifecycle

Migration `016_inference_workload_lifecycle.sql` adds the workload status and a leased ensure/delete outbox. Existing active configurations get an initial ensure event so current GPU/CPU workloads can be adopted by the controller. Migration `017_inference_runtime_options.sql` stores context and thread settings; migration `027_inference_context_size_cap.sql` enforces 512-65,536 tokens for CPU-only and 512-131,072 for GPU-backed or hybrid profiles, along with the current rollout enum. Existing values within those profile ceilings remain valid and are not rewritten; the migration rejects only values above the new ceilings. These are accepted limits, not guarantees of schedulability or model-native context length. Fresh installs no longer seed GPU or CPU instances; users create them through the portal. Creation queues provisioning; deletion first deactivates the row and queues removal. Migration `026_bounded_inference_workload_retries.sql` adds terminal failed events and fixed error states. Acknowledgment records ready/deleted, retries only transient capacity/infrastructure failures with bounded backoff, and makes invalid/runtime failures terminal. The portal polls lifecycle state while an operation is active.

The portal and LangGraph remain in namespace `codefactory`; inference Services, Deployments, artifacts, and the reconciler remain in namespace `inference`. Kustomize publishes the existing CPU/GPU Deployment specs as read-only controller templates rather than managing live inference Services/Deployments. This prevents a later overlay apply from recreating a workload deleted through the portal. The reconciler alone has namespace-scoped Deployment and Service create/get/patch/delete permissions; it adopts only the two known default workloads and later requires its ownership labels before mutation or deletion. LangGraph has a dedicated read-only ClusterRole that lists Nodes and Pods cluster-wide, solely to calculate supported Tesla P40 GPU capacity and scheduler-available memory on `k8s-node01`; its existing namespace-scoped inference diagnostics permissions are separate.

LangGraph `/readyz` reports API process readiness so the management portal remains usable when no inference instance exists. The event worker separately checks the local model endpoint before claiming task events, so no model-backed work starts until the user-created workload is healthy.

## Durable rollout handoff

Migrations `011_inference_model_rollouts.sql` and `012_multiple_inference_instances.sql` add the versioned rollout outbox and support additional prefixed instance IDs. Shared download completion does not select an instance or create a rollout. Migration `013_global_model_downloads.sql` supersedes pending/leased events created by the former instance-coupled download flow and resets its in-progress per-instance download/rollout indicators. Migration `014_inference_model_apply.sql` decouples rollout requests from download records; each accepted per-instance PUT atomically saves the desired filename and creates a rollout event, including when reapplying the unchanged filename after `not_requested` or `failed`.

Run the reconciler as a separate process/workload. Set `MODEL_RECONCILER_TOKEN` on the LangGraph service and inject the exact same secret value into the reconciler as its bearer token. This token is separate from `INTERNAL_SERVICE_TOKEN`; the reconciler needs no portal credential. The reconciler calls these endpoints over the internal service network:

Reconciler environment:

- `LANGGRAPH_SERVICE_URL` (required): internal LangGraph service base URL, such as `http://langgraph-service:8000`; endpoint paths below are appended without a trailing slash.
- `MODEL_RECONCILER_TOKEN` (required): dedicated bearer secret, identical to the LangGraph service setting and distinct from `INTERNAL_SERVICE_TOKEN`.
- `MODEL_ROLLOUT_POLL_SECONDS` (optional, default `5`): delay after a claim returns no event or a retryable transport error; must be positive.
- `MODEL_ROLLOUT_LEASE_SECONDS` (optional, default `120`): claim lease requested on each claim; integer range `30` through `900`. The reconciler must finish and acknowledge before `lease_until`; otherwise the service makes the event claimable again.

`POST /internal/reconciler/inference-model-rollouts/claim`

Request:

```json
{"lease_seconds": 120}
```

`lease_seconds` is optional (default `120`, range `30` through `900`). No work returns `{"event": null}`. A claimed event returns:

```json
{
	"event": {
		"event_id": "<uuid>",
		"instance_id": "gpu",
		"rollout_request_id": "<uuid>",
		"model_filename": "approved-model.gguf",
		"config_version": 7,
		"idempotency_key": "gpu:7:<download-request-uuid>",
		"lease_token": "<uuid>",
		"lease_until": "<RFC3339 timestamp>",
		"attempts": 1
	}
}
```

New instance IDs are 10 lowercase Base32 characters; persisted legacy IDs remain valid for existing rows and events. The filename is the owner-approved basename, not a path or URL. Use `idempotency_key` as the idempotency key for the per-instance Deployment update. Claims are at-least-once: expired leases are reclaimed with a new lease token and the same event/idempotency key. Before delivery, the service matches the event's download request ID, filename, and config version against the current ready configuration; old events are discarded as `superseded`. While an event is pending or leased, portal edits and another download request for that instance are rejected with `409`.

After the Deployment update succeeds or fails, acknowledge with:

`POST /internal/reconciler/inference-model-rollouts/{event_id}/ack`

```json
{"lease_token": "<uuid from claim>", "outcome": "succeeded"}
```

`outcome` is exactly `succeeded` or `failed`. A failed acknowledgment records only the fixed owner-safe message `Model rollout failed; verify the inference deployment and retry.`; the endpoint does not accept or persist internal exception text, credentials, or Kubernetes details. Response:

```json
{"event_id": "<uuid>", "status": "succeeded"}
```

The status may also be `failed` or `superseded`. Repeating the same terminal acknowledgment with the same lease token returns the same status. A stale/expired lease returns `409`; an unknown event returns `404`. Both endpoints require `Authorization: Bearer $MODEL_RECONCILER_TOKEN`. Missing token configuration returns `503`; incorrect credentials return `401`.

The portal's rollout status is one of `not_requested`, `pending`, `rolling_out`, `ready`, or `failed`; it is not the download status. `waiting_for_download` was removed when shared downloads were decoupled from per-instance rollouts and is not a supported current status. A download failure never generates a rollout event. Successful rollout status means the reconciler acknowledged the update, not that Kubernetes health checks or model inference were independently verified.

The reconciler Role can get/create/patch/delete Deployments and Services in the `inference` namespace so it can manage configured instances. Kubernetes RBAC cannot constrain create by resource name; the controller validates the instance ID, derives a fixed resource name, and requires ownership labels before mutation or deletion. Keep unrelated workloads out of this namespace. It does not need write access to the model PVC. The downloader remains without Kubernetes credentials or patch permissions.

The worker process must have effective supplemental group GID `20000`. `MODEL_DIRECTORY` must be a real directory on the prepared model volume, group-owned by GID 20000, setgid, and group-writable. The worker refuses to publish unless its temporary file inherits GID 20000; final artifacts are mode `0640`. Temporary files are created inside that same directory, SHA-256 is checked before `os.replace`, and the directory is synced after publication. Inference containers continue to mount the model volume read-only. This contract does not change or deploy any Kubernetes workload.

## URL, network, and artifact policy

Requests require a safe `.gguf` basename supplied as owner-selected model metadata; it is never taken from a redirect's `Location` header. The submitted URL must be HTTPS on exactly `huggingface.co`, use the default HTTPS port, and have no userinfo, fragment, or credential-like query keys. Before enqueueing, the service resolves the exact requested file from Hugging Face model-tree metadata and requires a valid LFS SHA-256; the durable request stores that digest and an immutable `resolve` URL. The worker still verifies the downloaded bytes against the digest before publishing.

The worker disables environment proxies and follows at most five HTTPS redirects, limited to `huggingface.co` and its Hugging Face CDN domains (`*.huggingface.co` and `*.hf.co`). Before each connection it resolves the destination, rejects every non-global/reserved/private/loopback/link-local/multicast/unspecified answer, and connects to one of the checked public IPs while retaining TLS hostname verification. A 30-minute overall deadline and bounded socket timeouts apply. The body is streamed with identity encoding, and both `Content-Length` and actual streamed bytes are capped at 100 GiB. The digest is verified before an atomic publish; partial files are removed on every failure. No credentials or raw exception messages are included in public status.

## Metrics mapping

Set `PROMETHEUS_URL` to the Prometheus-compatible API base URL. The service uses `/api/v1/query` and queries the configured `inference_instance` label for each row. It matches Pods from `llama-cpp-server-*` Deployments in namespace `inference`; whether to query VRAM is determined by the instance's configured GPU count, not by its ID:

- RAM is `container_memory_working_set_bytes` summed for the inference container.
- Framebuffer used/free are `DCGM_FI_DEV_FB_USED` and `DCGM_FI_DEV_FB_FREE`; DCGM samples must carry `namespace` and `pod` labels matching the inference pod.
- VRAM bytes are calculated from DCGM MiB samples.

Each metric includes a nullable value and `available`, `stale`, or `unavailable` state. Samples older than 120 seconds are marked stale; absent configuration, failed queries, or absent series are unavailable and never synthesized as zero. VRAM fields for CPU-only instances are unavailable. The UI shows configured GPU count, CPU threads, and RAM request separately from observed usage; GPU-backed instances show both RAM and VRAM used/total, preserving each underlying sample state. Workload and rollout details are available through a keyboard/touch disclosure as well as the hover title.

The API and UI define the contract only. Prometheus scraping, DCGM deployment/configuration, inference pod relabeling, and workload reconciliation remain a separate infrastructure step.
