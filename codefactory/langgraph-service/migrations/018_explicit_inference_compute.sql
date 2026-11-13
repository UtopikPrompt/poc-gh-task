ALTER TABLE langgraph_service.inference_instance_config
    ADD COLUMN compute_type TEXT,
    ADD COLUMN gpu_count SMALLINT;

UPDATE langgraph_service.inference_instance_config
SET compute_type = CASE WHEN instance_id LIKE 'cpu%' THEN 'cpu' ELSE 'gpu' END,
    gpu_count = CASE WHEN instance_id LIKE 'cpu%' THEN 0 ELSE 2 END;

ALTER TABLE langgraph_service.inference_instance_config
    ALTER COLUMN compute_type SET NOT NULL,
    ALTER COLUMN gpu_count SET NOT NULL,
    DROP CONSTRAINT inference_instance_context_size_check,
    DROP CONSTRAINT inference_instance_threads_check,
    ADD CONSTRAINT inference_instance_compute_type_check
        CHECK (compute_type IN ('cpu', 'gpu')),
    ADD CONSTRAINT inference_instance_gpu_count_check
        CHECK (
            (compute_type = 'cpu' AND gpu_count = 0)
            OR (compute_type = 'gpu' AND gpu_count BETWEEN 1 AND 2)
        ),
    ADD CONSTRAINT inference_instance_context_size_check CHECK (
        context_size >= 512
        AND context_size <= CASE WHEN compute_type = 'cpu' THEN 4096 ELSE 16384 END
    ),
    ADD CONSTRAINT inference_instance_threads_check CHECK (
        threads BETWEEN 1 AND CASE WHEN compute_type = 'cpu' THEN 4 ELSE 8 END
    ),
    DROP CONSTRAINT inference_instance_config_instance_id_check,
    ADD CONSTRAINT inference_instance_config_instance_id_check
        CHECK (instance_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$');

ALTER TABLE langgraph_service.inference_model_rollout_outbox
    DROP CONSTRAINT inference_model_rollout_outbox_instance_id_check,
    ADD CONSTRAINT inference_model_rollout_outbox_instance_id_check
        CHECK (instance_id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$');