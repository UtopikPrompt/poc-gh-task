ALTER TABLE langgraph_service.inference_workload_outbox
    DROP CONSTRAINT IF EXISTS inference_workload_outbox_status_check,
    DROP CONSTRAINT IF EXISTS inference_workload_outbox_check,
    DROP CONSTRAINT IF EXISTS inference_workload_outbox_lease_state_check,
    ADD CONSTRAINT inference_workload_outbox_status_check
        CHECK (status IN ('pending', 'leased', 'succeeded', 'failed')),
    ADD CONSTRAINT inference_workload_outbox_lease_state_check CHECK (
        (status = 'leased' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
        OR (status = 'pending' AND lease_token IS NULL AND lease_until IS NULL)
        OR (status = 'succeeded' AND lease_token IS NULL AND lease_until IS NULL
            AND completed_lease_token IS NOT NULL)
        OR (status = 'failed' AND lease_token IS NULL AND lease_until IS NULL
            AND completed_lease_token IS NULL)
    );

ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_config_workload_error_check;

UPDATE langgraph_service.inference_instance_config
SET workload_error =
    'Inference workload configuration or runtime failed. Review the selected model and resources, then delete and recreate the instance.'
WHERE workload_error =
    'Inference workload reconciliation failed; check the inference controller and retry.';

ALTER TABLE langgraph_service.inference_instance_config
    ADD CONSTRAINT inference_instance_config_workload_error_check CHECK (
        workload_error IS NULL OR workload_error IN (
            'Inference runtime could not allocate memory for this context. Reduce context size or provide more runtime memory, then recreate the instance.',
            'Insufficient CPU is available on eligible nodes. Lower the CPU thread request and recreate the workload.',
            'Insufficient memory is available on eligible nodes. Lower the RAM request and recreate the workload.',
            'Inference workload is waiting for CPU, memory, or GPU capacity; retrying automatically.',
            'Inference controller is temporarily unavailable; retrying automatically.',
            'Inference workload could not be reconciled after 5 attempts. Check Kubernetes capacity and controller health, then delete and recreate the instance.',
            'Inference workload configuration or runtime failed. Review the selected model and resources, then delete and recreate the instance.'
        )
    );