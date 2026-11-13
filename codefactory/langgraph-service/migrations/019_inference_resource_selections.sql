ALTER TABLE langgraph_service.inference_instance_config
    ADD COLUMN cpu_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ALTER COLUMN threads DROP NOT NULL,
    DROP CONSTRAINT inference_instance_compute_type_check,
    DROP CONSTRAINT inference_instance_gpu_count_check,
    DROP CONSTRAINT inference_instance_context_size_check,
    DROP CONSTRAINT inference_instance_threads_check;

UPDATE langgraph_service.inference_instance_config
SET cpu_enabled = compute_type = 'cpu',
    threads = CASE WHEN compute_type = 'cpu' THEN threads ELSE NULL END;

ALTER TABLE langgraph_service.inference_instance_config
    DROP COLUMN compute_type,
    ADD CONSTRAINT inference_instance_gpu_count_check
        CHECK (gpu_count BETWEEN 0 AND 32),
    ADD CONSTRAINT inference_instance_resource_selection_check
        CHECK (gpu_count > 0 OR cpu_enabled),
    ADD CONSTRAINT inference_instance_context_size_check CHECK (
        context_size >= 512
        AND context_size <= CASE WHEN gpu_count = 0 THEN 4096 ELSE 16384 END
    ),
    ADD CONSTRAINT inference_instance_threads_check CHECK (
        (cpu_enabled AND threads IS NOT NULL
            AND threads BETWEEN 1 AND CASE WHEN gpu_count = 0 THEN 4 ELSE 8 END)
        OR (NOT cpu_enabled AND threads IS NULL)
    );