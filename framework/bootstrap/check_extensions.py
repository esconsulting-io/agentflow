"""Check configured extensions without starting services or connecting to a tenant."""

import logging
import sys

from framework.content_sources.registry import ExtensionLoadError, PackagedViewError
from framework.security.redaction import redact_text


def main() -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        from framework.bootstrap.startup import Application  # noqa: PLC0415  # LAYER-1[registration]: CLI logs

        result = Application().load_composition(create_services=False)
    except (ExtensionLoadError, PackagedViewError) as exc:
        print(redact_text(str(exc)), file=sys.stderr)
        return 2
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: extension failures can contain private settings
    except Exception as exc:  # noqa: BLE001 - third-party errors can contain arbitrary settings
        print(f"Extension loading failed ({type(exc).__name__}). Check registration and content.", file=sys.stderr)
        return 2
    finally:
        logging.disable(previous)

    status = 0
    for summary, has_unused in result.summaries():
        print(summary)
        if has_unused:
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
