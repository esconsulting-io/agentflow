"""Read-only by default; apply only after separately approved, complete drain.

A well-formed receipt is an operator attestation, not live infrastructure proof.
No HTTP endpoint, cloud call, deployment, ingress freeze or task drain is added.
"""

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from agentflow_core.catalog_authoring.catalog_ownership_activation import (
    CatalogOwnershipActivationInvalid,
    change_catalog_ownership_activation,
    parse_drain_receipt,
)
from agentflow_core.tenant_discovery import build_tenant_database_url, normalize_tenant_name


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--tenant", required=True)
    result.add_argument("--drain-receipt", type=Path)
    result.add_argument("--receipt-sha256")
    result.add_argument("--expected-activation-revision", type=int)
    result.add_argument("--apply", action="store_true")
    result.add_argument("--deactivate", action="store_true")
    result.add_argument("--acknowledge-pre-owner-drain", action="store_true")
    return result


async def run(args: argparse.Namespace) -> dict:
    if normalize_tenant_name(args.tenant) != args.tenant:
        raise CatalogOwnershipActivationInvalid("Tenant must be its exact canonical name.")
    if args.apply and args.expected_activation_revision is None:
        raise CatalogOwnershipActivationInvalid("Apply requires an exact activation revision.")
    if args.apply and not args.deactivate and not args.acknowledge_pre_owner_drain:
        raise CatalogOwnershipActivationInvalid("Activation requires an acknowledged, separately verified drain.")
    raw = None
    if args.drain_receipt is not None:
        if not args.drain_receipt.is_file():
            raise CatalogOwnershipActivationInvalid("Drain receipt must be a regular local file.")
        with args.drain_receipt.open("rb") as source:
            raw = source.read(65537)
        parse_drain_receipt(raw, args.receipt_sha256)
    elif args.receipt_sha256 is not None:
        raise CatalogOwnershipActivationInvalid("Receipt digest requires a receipt file.")
    if args.apply and not args.deactivate and raw is None:
        raise CatalogOwnershipActivationInvalid("Activation requires a drain receipt.")
    engine = create_async_engine(make_url(build_tenant_database_url(args.tenant)).set(drivername="postgresql+asyncpg"))
    try:
        async with AsyncSession(engine) as session, session.begin():
            if not args.apply:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            return await change_catalog_ownership_activation(
                session,
                tenant=args.tenant,
                expected_revision=args.expected_activation_revision,
                receipt_raw=raw,
                receipt_sha256=args.receipt_sha256,
                deactivate=args.deactivate,
                apply=args.apply,
            )
    finally:
        await engine.dispose()


def main() -> None:
    args = parser().parse_args()
    try:
        report = asyncio.run(run(args))
    except (CatalogOwnershipActivationInvalid, OSError, SQLAlchemyError):
        # Unexpected receipt contents and connection strings must not be echoed.
        raise SystemExit("Catalog ownership operation rejected; no approved activation was completed.") from None
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
