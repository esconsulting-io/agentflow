"""Require a description for new and edited public HTTP operations."""

import argparse
import json
from pathlib import Path

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    base = json.loads(args.base.read_text())["paths"]
    candidate = json.loads(args.candidate.read_text())["paths"]
    missing = []
    for path, routes in candidate.items():
        for method in sorted(HTTP_METHODS.intersection(routes)):
            operation = routes[method]
            if operation != base.get(path, {}).get(method) and not operation.get("description", "").strip():
                missing.append(f"{method.upper()} {path}")

    if missing:
        raise SystemExit("Add a route docstring or FastAPI description for:\n" + "\n".join(missing))


if __name__ == "__main__":
    main()
