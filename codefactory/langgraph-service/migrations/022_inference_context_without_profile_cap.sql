ALTER TABLE langgraph_service.inference_instance_config
    DROP CONSTRAINT inference_instance_context_size_check,
    ADD CONSTRAINT inference_instance_context_size_check
        CHECK (context_size >= 512);