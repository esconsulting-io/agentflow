"""Check configured extensions without starting services or connecting to a tenant."""

import logging
import sys

from agentflow_core.content_sources.registry import ExtensionLoadError, ExtensionLoadResult, PackagedViewError
from agentflow_core.security.redaction import redact_text


def check() -> ExtensionLoadResult:
    """Run real offline composition with the same safe diagnostics for the CLI and test kit."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        from agentflow_core.bootstrap.startup import Application  # noqa: PLC0415  # LAYER-1[registration]: CLI logs

        return Application().load_composition(create_services=False)
    except (ExtensionLoadError, PackagedViewError) as exc:
        raise ExtensionLoadError(redact_text(str(exc))) from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: extension failures can contain private settings
    except Exception as exc:  # noqa: BLE001 - third-party errors can contain arbitrary settings
        raise ExtensionLoadError(
            f"Extension loading failed ({type(exc).__name__}). Check registration and content."
        ) from None
    finally:
        logging.disable(previous)


def main() -> int:
    try:
        result = check()
    except ExtensionLoadError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    status = 0
    for summary, has_unused in result.summaries():
        print(summary)
        if has_unused:
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
