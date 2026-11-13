ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_context_size_check,
    ADD CONSTRAINT inference_instance_context_size_check CHECK (
        context_size >= 512
        AND context_size <= CASE WHEN gpu_count = 0 THEN 4096 ELSE 2147483647 END
    ),
    DROP CONSTRAINT inference_instance_config_workload_error_check,
    ADD CONSTRAINT inference_instance_config_workload_error_check CHECK (
        workload_error IS NULL OR workload_error IN (
            'Inference workload reconciliation failed; check the inference controller and retry.',
            'Inference runtime could not allocate memory for this context. Reduce context size or provide more runtime memory, then recreate the instance.'
        )
    );
