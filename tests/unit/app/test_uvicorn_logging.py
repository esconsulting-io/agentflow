from __future__ import annotations

from copy import deepcopy
from io import StringIO
import json
import logging
import logging.config
from pathlib import Path

import uvicorn

UVICORN_LOG_CONFIG = Path(__file__).parents[3] / "agentflow_core" / "config" / "uvicorn_logging.json"


def test_uvicorn_errors_are_emitted_as_single_structured_error_events() -> None:
    uvicorn.Config("agentflow_core.main:app", log_config=str(UVICORN_LOG_CONFIG))
    original_config = deepcopy(uvicorn.config.LOGGING_CONFIG)

    try:
        error_logger = logging.getLogger("uvicorn.error")
        assert len(error_logger.handlers) == 1

        handler = error_logger.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        captured = StringIO()
        original_stream = handler.setStream(captured)

        try:
            try:
                raise AttributeError("'NoneType' object has no attribute 'get_running_loop'")
            except AttributeError:
                error_logger.error("Exception in ASGI application", exc_info=True)
        finally:
            handler.setStream(original_stream)

        output = captured.getvalue()
        assert output.count("\n") == 1
        payload = json.loads(output)
        assert payload["level"] == "ERROR"
        assert payload["message"] == "Exception in ASGI application"
        assert "get_running_loop" in payload["exception"]
    finally:
        logging.config.dictConfig(original_config)
