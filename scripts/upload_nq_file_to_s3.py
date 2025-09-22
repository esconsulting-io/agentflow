import argparse
import asyncio
import sys
from pathlib import Path as _P

# Ensure project root is on sys.path
sys.path.append(str(_P(__file__).resolve().parents[1]))

from framework.services import ServiceRegistry
from framework.services.s3_service import get_s3_service


async def main():
    parser = argparse.ArgumentParser(
        description="Upload a corpus file to S3 under knowledge_bases/nq_open/corpus/"
    )
    parser.add_argument("--file", required=True, help="Local file path to upload")
    args = parser.parse_args()

    local_path = args.file
    filename = _P(local_path).name

    # Ensure S3 service registered
    s3 = (
        ServiceRegistry.get("s3_service")
        if ServiceRegistry.has("s3_service")
        else get_s3_service()
    )
    ServiceRegistry.register("s3_service", s3)

    key = await s3.upload_file(
        str(local_path),
        "knowledge_bases",
        "nq_open",
        "corpus",
        filename,
        metadata={"dataset": "nq_open", "file_type": "wiki_plaintext"},
        content_type="text/plain",
    )
    print("uploaded", key)


if __name__ == "__main__":
    asyncio.run(main())
