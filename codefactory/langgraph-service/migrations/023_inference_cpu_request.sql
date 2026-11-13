ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_threads_check,
    ADD CONSTRAINT inference_instance_threads_check CHECK (
        (cpu_enabled AND threads IS NOT NULL AND threads >= 1
            AND (gpu_count = 0 OR threads <= 8))
        OR (NOT cpu_enabled AND threads IS NULL)
    ),
    DROP CONSTRAINT inference_instance_config_workload_error_check,
    ADD CONSTRAINT inference_instance_config_workload_error_check CHECK (
        workload_error IS NULL OR workload_error IN (
            'Inference workload reconciliation failed; check the inference controller and retry.',
            'Inference runtime could not allocate memory for this context. Reduce context size or provide more runtime memory, then recreate the instance.',
            'Insufficient CPU is available on eligible nodes. Lower the CPU thread request and recreate the workload.'
        )
    );