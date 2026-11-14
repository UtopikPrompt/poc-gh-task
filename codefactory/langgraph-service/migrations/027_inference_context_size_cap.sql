DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM langgraph_service.inference_instance_config
        WHERE context_size > CASE WHEN gpu_count = 0 THEN 65536 ELSE 131072 END
    ) THEN
        RAISE EXCEPTION
            'Existing inference contexts exceed the new profile limits; reduce them before applying migration 027.';
    END IF;
END $$;

ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_context_size_check,
    ADD CONSTRAINT inference_instance_context_size_check
        CHECK (
            context_size >= 512
            AND context_size <= CASE WHEN gpu_count = 0 THEN 65536 ELSE 131072 END
        ),
    DROP CONSTRAINT inference_instance_config_rollout_status_check,
    ADD CONSTRAINT inference_instance_config_rollout_status_check CHECK (
        rollout_status IN ('not_requested', 'pending', 'rolling_out', 'ready', 'failed')
    );