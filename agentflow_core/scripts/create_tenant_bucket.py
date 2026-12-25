"""Create and harden the S3 bucket of the tenant named by ``TENANT``; an existing bucket is kept."""

from __future__ import annotations

import asyncio
import os

from agentflow_core.storage.s3_service import S3Service


def main() -> None:
    service = S3Service(os.environ["TENANT"])
    created = asyncio.run(service.ensure_bucket_provisioned())
    print(f"File storage bucket {'created' if created else 'ready'}: {service.bucket_name}", flush=True)


if __name__ == "__main__":
    main()
