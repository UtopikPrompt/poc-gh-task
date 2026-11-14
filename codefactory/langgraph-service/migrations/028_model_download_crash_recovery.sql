ALTER TABLE langgraph_service.inference_model_download_request
    DROP CONSTRAINT inference_model_download_request_public_error_check,
    ADD CONSTRAINT inference_model_download_request_public_error_check CHECK (
        public_error IS NULL OR public_error IN (
            'Model artifact SHA-256 did not match.',
            'Model artifact exceeds the 100 GiB size limit.',
            'Model download was rejected by URL or network safety policy.',
            'Model download failed; verify artifact availability and retry.',
            'Model download stopped after 5 worker attempts; check worker health and submit a new request to retry.'
        )
    );