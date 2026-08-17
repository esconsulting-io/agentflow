from pathlib import Path
import warnings

# Snowflake-connector-python vendors an older `requests` that complains when newer
# urllib3 / chardet / charset_normalizer versions are installed. Snowflake operations
# still work; the warning is noise. Filter it before any agentflow module imports
# snowflake.connector.
warnings.filterwarnings(
    "ignore",
    message=r"urllib3 \(.*\) or chardet \(.*\)/charset_normalizer \(.*\) doesn't match a supported version!",
    module=r"snowflake\.connector\.vendored\.requests",
)

from app.asgi import app  # noqa: F401, E402 — uvicorn resolves "main:app" from this module

_UVICORN_LOG_CONFIG_PATH = str(Path(__file__).resolve().parent / "config" / "uvicorn_logging.json")

if __name__ == "__main__":
    import contextlib
    import os

    from framework.logging.enhanced_logger import LogEventType, get_logger

    logger = get_logger()

    def _kill_process_on_port(port: int):
        """Kill any process running on the specified port."""
        import signal
        import subprocess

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
                f"Could not kill process on port {port}: {kill_err}",
                event=LogEventType.SYSTEM_WARNING,
            )

    import uvicorn

    port = 8000
    try:
        _kill_process_on_port(port)
        logger.info(
            f"Starting Uvicorn server on port {port}...",
            event=LogEventType.SYSTEM_INFO,
        )
        uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False, log_config=_UVICORN_LOG_CONFIG_PATH)
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
