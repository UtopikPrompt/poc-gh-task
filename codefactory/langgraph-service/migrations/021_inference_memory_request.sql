ALTER TABLE langgraph_service.inference_instance_config
    ADD COLUMN memory_request_gib SMALLINT;

UPDATE langgraph_service.inference_instance_config
SET memory_request_gib = CASE WHEN gpu_count = 0 THEN 2 ELSE 56 END;

ALTER TABLE langgraph_service.inference_instance_config
    ALTER COLUMN memory_request_gib SET NOT NULL,
    ADD CONSTRAINT inference_instance_memory_request_gib_check
        CHECK (memory_request_gib BETWEEN 1 AND 128);
