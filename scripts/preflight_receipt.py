"""Exit successfully only for a matching Bugspray preflight receipt."""

import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode, urlsplit
from uuid import UUID


def request_json(url: str, token: str, payload: dict | None = None) -> dict:
    # Never follow redirects with a bearer token.
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username is not None or not token:
        raise ValueError("Invalid authenticated request")
    connection = HTTPSConnection(target.hostname, target.port, timeout=10)
    try:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        path = target.path + ("?" + target.query if target.query else "")
        if payload is None:
            connection.request("GET", path, headers=headers)
        else:
            connection.request("POST", path, json.dumps(payload), headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Unexpected HTTP status")
        data = json.loads(response.read())
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        return data
    finally:
        connection.close()


def covered() -> bool:
    env = os.environ
    if (
        env["GITHUB_EVENT_NAME"] != "pull_request"
        or not env["GITHUB_REPOSITORY"]
        or env["HEAD_REPOSITORY"] != env["GITHUB_REPOSITORY"]
    ):
        return False
    checks = env["CHECK_NAMES"].splitlines()
    origin = env["WORKSPACE_ORIGIN"].rstrip("/")
    audience = env["OIDC_AUDIENCE"]
    if not checks or not all(checks) or not audience or not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]+)?", origin):
        return False
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
    digest = hashlib.sha256(Path("ci/checks.toml").read_bytes()).hexdigest()
    url = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
    url += ("&" if "?" in url else "?") + urlencode({"audience": audience})
    jwt = request_json(url, env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])["value"]
    if not isinstance(jwt, str) or not jwt:
        return False
    match = request_json(
        origin + "/api/preflight/lookup",
        jwt,
        {"mergedTreeSha": tree, "manifestDigest": digest, "checks": checks},
    )
    if match.get("covered") is not True:
        return False
    receipt, login = match["receiptId"], match["githubLogin"]
    if (
        not isinstance(receipt, str)
        or str(UUID(receipt)) != receipt
        or not isinstance(login, str)
        or not re.fullmatch(r"[a-zA-Z0-9-]{1,39}", login)
    ):
        return False
    note = f"Bugspray receipt `{receipt}` from @{login} covers {', '.join(checks)}."
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        print(note, file=summary)
    print(note)
    return True


def main() -> int:
    try:
        return 0 if covered() else 1
    except (KeyError, ValueError, OSError, HTTPException, subprocess.SubprocessError):
        # Never log request details or token-bearing exception messages.
        return 1


if __name__ == "__main__":
    sys.exit(main())
