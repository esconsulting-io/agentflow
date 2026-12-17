"""Only a matching receipt may suppress GitHub checks."""

import hashlib
import json
import subprocess
from unittest.mock import MagicMock

import pytest

from scripts import preflight_receipt

RECEIPT = "de3c2539-0032-40d2-913f-b30732147ab5"
MATCH = {"covered": True, "receiptId": RECEIPT, "githubLogin": "octocat"}


@pytest.fixture
def lookup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci/checks.toml").write_bytes(b"version = 1\n")
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "add", "ci"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=t@example.org", "commit", "-qm", "merge"], check=True
    )
    for key, value in {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REPOSITORY": "org/project",
        "HEAD_REPOSITORY": "org/project",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "WORKSPACE_ORIGIN": "https://workspace.example",
        "CHECK_NAMES": "test / unit\ntest / integration\ntest\n",
        "OIDC_AUDIENCE": "bugspray-preflight",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://issuer.example/token?job=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
    }.items():
        monkeypatch.setenv(key, value)
    issuer, workspace = MagicMock(), MagicMock()
    connections = MagicMock(side_effect=[issuer, workspace])
    monkeypatch.setattr(preflight_receipt, "HTTPSConnection", connections)
    issuer.getresponse.return_value.status = 200
    issuer.getresponse.return_value.read.return_value = b'{"value":"jwt"}'
    response = workspace.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(MATCH).encode()
    return connections, issuer, workspace


def test_receipt_covers_exact_tree_manifest_and_all_checks(lookup, tmp_path, capsys):
    connections, issuer, workspace = lookup
    assert preflight_receipt.main() == 0
    assert [call.args[0] for call in connections.call_args_list] == ["issuer.example", "workspace.example"]
    assert issuer.request.call_args.args == ("GET", "/token?job=1&audience=bugspray-preflight")
    assert issuer.request.call_args.kwargs["headers"]["Authorization"] == "Bearer request-token"
    method, path, body, headers = workspace.request.call_args.args
    assert (method, path, headers["Authorization"]) == ("POST", "/api/preflight/lookup", "Bearer jwt")
    assert json.loads(body) == {
        "mergedTreeSha": subprocess.check_output(["git", "write-tree"], text=True).strip(),
        "manifestDigest": hashlib.sha256(b"version = 1\n").hexdigest(),
        "checks": ["test / unit", "test / integration", "test"],
    }
    note = f"Bugspray receipt `{RECEIPT}` from @octocat covers test / unit, test / integration, test.\n"
    assert capsys.readouterr().out == (tmp_path / "summary").read_text() == note


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, '{"covered":false}'),
        (200, "invalid"),
        (200, '{"covered":true}'),
        (200, json.dumps(dict(MATCH, covered="true"))),
        (200, json.dumps(dict(MATCH, receiptId="bad"))),
        (302, json.dumps(MATCH)),
        (503, json.dumps(MATCH)),
        (200, TimeoutError()),
        (200, ConnectionError()),
    ],
)
def test_unconfirmed_receipt_runs_checks(lookup, tmp_path, status, body):
    response = lookup[2].getresponse.return_value
    response.status = status
    if isinstance(body, Exception):
        response.read.side_effect = body
    else:
        response.read.return_value = body.encode()
    assert preflight_receipt.main() == 1
    assert not (tmp_path / "summary").exists()


@pytest.mark.parametrize(
    ("key", "value"), [("GITHUB_EVENT_NAME", "push"), ("HEAD_REPOSITORY", "fork/project"), ("WORKSPACE_ORIGIN", "")]
)
def test_ineligible_lookup_never_requests_token(lookup, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert preflight_receipt.main() == 1
    lookup[0].assert_not_called()


def test_oidc_refusal_does_not_forward_token(lookup):
    _, issuer, workspace = lookup
    issuer.getresponse.return_value.status = 403
    assert preflight_receipt.main() == 1
    workspace.request.assert_not_called()
