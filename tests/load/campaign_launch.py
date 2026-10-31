"""Wait for the parent to persist recovery ownership before executing load."""

import os
import sys


def main() -> int:
    descriptor = int(sys.argv[1])
    try:
        authorized = os.read(descriptor, 1) == b"\x01"
    finally:
        os.close(descriptor)
    if not authorized:
        return 1
    os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
    return 1


if __name__ == "__main__":
    sys.exit(main())
