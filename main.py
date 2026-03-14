from app.asgi import app  # noqa: F401 — uvicorn resolves "main:app" from this module

if __name__ == "__main__":
    from framework.logging.enhanced_logger import LogEventType, get_logger

    logger = get_logger()

    def _kill_process_on_port(port: int):
        """Kill any process running on the specified port."""
        import subprocess

        try:
            cmd = f"lsof -ti tcp:{port} | xargs kill -9"
            subprocess.run(cmd, shell=True, check=False)
        except Exception as kill_err:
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
        uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
