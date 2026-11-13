ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_config_workload_error_check,
    ADD CONSTRAINT inference_instance_config_workload_error_check CHECK (
        workload_error IS NULL OR workload_error IN (
            'Inference workload reconciliation failed; check the inference controller and retry.',
            'Inference runtime could not allocate memory for this context. Reduce context size or provide more runtime memory, then recreate the instance.',
            'Insufficient CPU is available on eligible nodes. Lower the CPU thread request and recreate the workload.',
            'Insufficient memory is available on eligible nodes. Lower the RAM request and recreate the workload.'
        )
    );