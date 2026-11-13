#!/usr/bin/env python3
"""Copy tenant LLM model availability from one AgentFlow instance to another.

Local evals read enabled models from your local tenant database.
Changes made on a shared instance do not appear locally until you sync them.

Examples:

  # Pull shared-instance tenant models into local AgentFlow (typical fix)
  uv run python scripts/sync_tenant_model_availability.py \\
    --from-url https://agentflow.example.com \\
    --to-url http://localhost:8001 \\
    --token "$GRAPHQL_DEFAULT_BEARER_TOKEN" \\
    --tenant your-tenant

  # Dry run: show what would change
  uv run python scripts/sync_tenant_model_availability.py \\
    --from-url https://agentflow.example.com \\
    --to-url http://localhost:8001 \\
    --token "$GRAPHQL_DEFAULT_BEARER_TOKEN" \\
    --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any
import urllib.error
import urllib.request

TENANT_HEADER = "x-agentflow-tenant"


def _request_json(
    method: str,
    url: str,
    *,
    token: str | None = None,
    tenant: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    if tenant:
        headers[TENANT_HEADER] = tenant
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            if not raw.strip():
                return None
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed with HTTP {exc.code}: {detail}") from exc


def fetch_enabled_models(base_url: str, *, token: str | None, tenant: str) -> list[str]:
    normalized = base_url.rstrip("/")

    # Prefer admin config when available — it returns the exact persisted selection.
    if token:
        try:
            config = _request_json(
                "GET",
                f"{normalized}/api/v1/llm/config",
                token=token,
                tenant=tenant,
            )
            enabled = config.get("enabled_models") if isinstance(config, dict) else None
            if isinstance(enabled, list) and enabled:
                return [str(model).strip() for model in enabled if str(model).strip()]
        except RuntimeError:
            pass

    models = _request_json(
        "GET",
        f"{normalized}/api/v1/models?scope=tenant",
        token=token,
        tenant=tenant,
    )
    if not isinstance(models, list):
        raise RuntimeError(f"Unexpected models response from {normalized}: {models!r}")
    enabled = []
    for entry in models:
        if isinstance(entry, dict):
            model_id = entry.get("id")
            if isinstance(model_id, str) and model_id.strip():
                enabled.append(model_id.strip())
    if not enabled:
        raise RuntimeError(f"No tenant-enabled models returned from {normalized}")
    return enabled


def fetch_disabled_providers(base_url: str, *, token: str | None, tenant: str) -> list[str]:
    normalized = base_url.rstrip("/")
    if not token:
        return []
    try:
        config = _request_json(
            "GET",
            f"{normalized}/api/v1/llm/config",
            token=token,
            tenant=tenant,
        )
        disabled = config.get("disabled_providers") if isinstance(config, dict) else None
        if isinstance(disabled, list):
            return [str(provider).strip() for provider in disabled if str(provider).strip()]
    except RuntimeError:
        pass
    return []


def apply_availability(
    base_url: str,
    *,
    token: str | None,
    tenant: str,
    enabled_models: list[str],
    disabled_providers: list[str],
) -> dict[str, Any]:
    normalized = base_url.rstrip("/")
    payload = {
        "disabled_providers": disabled_providers,
        "enabled_models": enabled_models,
    }
    result = _request_json(
        "PUT",
        f"{normalized}/api/v1/llm/config/availability",
        token=token,
        tenant=tenant,
        body=payload,
    )
    if not isinstance(result, dict):
        raise RuntimeError(f"Unexpected availability response from {normalized}: {result!r}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from-url",
        default=os.environ.get("SYNC_MODELS_FROM_URL"),
        required=not os.environ.get("SYNC_MODELS_FROM_URL"),
        help="Source AgentFlow base URL (default: SYNC_MODELS_FROM_URL env var)",
    )
    parser.add_argument(
        "--to-url",
        default=os.environ.get("SYNC_MODELS_TO_URL", "http://localhost:8001"),
        help="Destination AgentFlow base URL (default: local dev container)",
    )
    parser.add_argument(
        "--tenant",
        default=os.environ.get("DEV_TENANT_NAME") or os.environ.get("TENANT"),
        required=not (os.environ.get("DEV_TENANT_NAME") or os.environ.get("TENANT")),
        help="Tenant name / database name",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("SYNC_MODELS_TOKEN")
        or os.environ.get("GRAPHQL_DEFAULT_BEARER_TOKEN")
        or os.environ.get("EVAL_M2M_TOKEN"),
        help="Bearer token for the source environment (required for shared dev)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the source list and diff without writing locally",
    )
    args = parser.parse_args()

    if not args.token and "localhost" not in args.from_url and "127.0.0.1" not in args.from_url:
        print(
            "ERROR: --token (or GRAPHQL_DEFAULT_BEARER_TOKEN) is required when pulling from shared dev.",
            file=sys.stderr,
        )
        return 1

    print(f"Fetching enabled models from {args.from_url} (tenant={args.tenant})...")
    source_models = fetch_enabled_models(args.from_url, token=args.token, tenant=args.tenant)
    source_disabled = fetch_disabled_providers(args.from_url, token=args.token, tenant=args.tenant)
    print(f"Source has {len(source_models)} enabled models.")

    try:
        local_models = fetch_enabled_models(args.to_url, token=None, tenant=args.tenant)
    except RuntimeError as exc:
        print(f"WARNING: could not read local models yet: {exc}")
        local_models = []

    missing_locally = sorted(set(source_models) - set(local_models))
    extra_locally = sorted(set(local_models) - set(source_models))

    if missing_locally:
        print("\nModels on source but missing locally:")
        for model in missing_locally:
            print(f"  + {model}")
    if extra_locally:
        print("\nModels enabled locally but not on source:")
        for model in extra_locally:
            print(f"  - {model}")
    if not missing_locally and not extra_locally and local_models:
        print("\nLocal list already matches source.")
        return 0

    kimi = [model for model in source_models if "kimi" in model.lower()]
    if kimi:
        print("\nKimi models on source:")
        for model in kimi:
            print(f"  {model}")

    if args.dry_run:
        print("\nDry run — no local changes made.")
        return 0

    print(f"\nApplying {len(source_models)} models to {args.to_url}...")
    result = apply_availability(
        args.to_url,
        token=None,
        tenant=args.tenant,
        enabled_models=source_models,
        disabled_providers=source_disabled,
    )
    applied = result.get("enabled_models")
    count = len(applied) if isinstance(applied, list) else len(source_models)
    print(f"Done. Local tenant now has {count} enabled models.")
    print("Refresh the Eval Runner page to see the updated list.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
