import gc
from pathlib import Path
import signal
import subprocess

# The imports build over a million objects that live as long as the process. The collector would walk them again and
# again, a fifth of the import time, and free next to nothing. Startup collects once (``freeze_startup_heap``).
gc.disable()
from agentflow_core.app.asgi import app  # noqa: E402, F401 — uvicorn resolves "main:app" from this module

gc.enable()

_UVICORN_LOG_CONFIG_PATH = str(Path(__file__).resolve().parent / "config" / "uvicorn_logging.json")

if __name__ == "__main__":
    import contextlib
    import os

    from agentflow_core.observability.enhanced_logger import LogEventType, get_logger
    from agentflow_core.security.redaction import exception_log_data

    logger = get_logger()

    def _kill_process_on_port(port: int):
        """Kill any process running on the specified port."""
        try:
            lsof = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}"],
                capture_output=True,
                text=True,
                check=False,
            )
            pids = [int(pid) for pid in lsof.stdout.split() if pid.strip().isdigit()]
            for pid in pids:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        except (OSError, ValueError) as kill_err:
            logger.warning(
                "Could not kill process on port",
                event=LogEventType.SYSTEM_WARNING,
                data={"port": port, **exception_log_data(kill_err)},
            )

    import uvicorn

    port = 8000
    try:
        _kill_process_on_port(port)
        logger.info(
            f"Starting Uvicorn server on port {port}...",
            event=LogEventType.SYSTEM_INFO,
        )
        uvicorn.run(
            "agentflow_core.main:app", host="0.0.0.0", port=port, reload=False, log_config=_UVICORN_LOG_CONFIG_PATH
        )
    except Exception as e:
        logger.exception(
            "Error starting server",
            event=LogEventType.SYSTEM_ERROR,
            data={"port": port, **exception_log_data(e)},
        )
