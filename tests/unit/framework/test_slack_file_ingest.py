from pathlib import Path
from typing import Any

import pytest

from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from agentflow_core.slack import file_ingest


class _FakeResponse:
    def __init__(self, *, json_body: dict[str, Any] | None = None, content: bytes = b"", status_code: int = 200):
        self._json_body = json_body
        self.content = content
        self.status_code = status_code
        self.headers = {"content-length": str(len(content))}

    def json(self) -> dict[str, Any]:
        if self._json_body is None:
            raise AssertionError("json() should not be called for this response")
        return self._json_body


class _FakeSession:
    def __init__(self, *, file_info: dict[str, Any], download_content: bytes = b"hello from slack"):
        self.file_info = file_info
        self.download_content = download_content
        self.calls: list[dict[str, Any]] = []

    async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if url.endswith("/files.info"):
            return _FakeResponse(json_body=self.file_info)
        if url.startswith("https://files.slack.com/"):
            return _FakeResponse(content=self.download_content)
        raise AssertionError(f"unexpected url: {url}")


def _files_info(**overrides: Any) -> dict[str, Any]:
    file_payload = {
        "id": "F123",
        "name": "report.txt",
        "title": "Report",
        "mimetype": "text/plain",
        "filetype": "text",
        "size": 16,
        "team": "T123",
        "user": "U123",
        "url_private": "https://files.slack.com/files-pri/T123-F123/report.txt?token=secret",
        "url_private_download": "https://files.slack.com/files-pri/T123-F123/download/report.txt?token=secret",
        "permalink": "https://workspace.slack.com/files/U123/F123/report.txt",
    }
    file_payload.update(overrides)
    return {"ok": True, "file": file_payload}


@pytest.mark.asyncio
async def test_ingest_slack_file_downloads_with_auth_persists_sanitized_provenance_and_cleans_temp() -> None:
    session = _FakeSession(file_info=_files_info(), download_content=b"hello from slack")
    captured: dict[str, Any] = {}

    async def fake_ingest_file(**kwargs: Any) -> dict[str, Any]:
        path = Path(kwargs["file_path"])
        assert path.exists()
        assert path.read_bytes() == b"hello from slack"
        captured.update(kwargs)
        return {"file_id": "attachment-1", "metadata": {"source_metadata": kwargs["source_metadata"]}}

    result = await file_ingest.ingest_slack_file(
        "F123",
        agent_id="MainAgent",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="auth0|user",
        session=session,
        bearer_token="xoxb-secret",
        ingest_file_fn=fake_ingest_file,
    )

    assert result["file_id"] == "attachment-1"
    assert captured["original_filename"] == "report.txt"
    assert captured["source"] == "slack"
    assert captured["source_metadata"] == {
        "provider": "slack",
        "slack_file_id": "F123",
        "filetype": "text",
        "mimetype": "text/plain",
        "name": "report.txt",
        "size": 16,
        "team_id": "T123",
        "title": "Report",
        "user_id": "U123",
    }
    assert "url_private" not in captured["source_metadata"]
    assert "permalink" not in captured["source_metadata"]
    assert not Path(captured["file_path"]).exists()
    assert not Path(captured["file_path"]).parent.exists()
    assert session.calls[0]["headers"] == {"Authorization": "Bearer xoxb-secret"}
    assert session.calls[0]["params"] == {"file": "F123"}
    assert session.calls[1]["headers"] == {"Authorization": "Bearer xoxb-secret"}


@pytest.mark.asyncio
async def test_ingest_slack_file_stages_a_hostile_name_inside_its_temp_dir_and_keeps_the_original() -> None:
    hostile_name = "..\\..\\re\x00port.txt"
    session = _FakeSession(file_info=_files_info(name=hostile_name), download_content=b"hello from slack")
    captured: dict[str, Any] = {}

    async def fake_ingest_file(**kwargs: Any) -> dict[str, Any]:
        path = Path(kwargs["file_path"])
        captured.update(kwargs, staged_bytes=path.read_bytes(), staged_name=path.name, staged_dir=path.parent.name)
        return {"file_id": "attachment-1"}

    await file_ingest.ingest_slack_file(
        "F123",
        agent_id="MainAgent",
        conversation_id="conv-1",
        tenant="tenant-a",
        session=session,
        bearer_token="xoxb-secret",
        ingest_file_fn=fake_ingest_file,
    )

    assert captured["staged_name"] == "re_port.txt"
    assert captured["staged_dir"].startswith("agentflow_slack_file_")
    assert captured["staged_bytes"] == b"hello from slack"
    assert captured["original_filename"] == hostile_name


@pytest.mark.asyncio
async def test_ingest_slack_file_rejects_unsupported_type_before_download() -> None:
    session = _FakeSession(
        file_info=_files_info(name="payload.exe", mimetype="application/x-msdownload", filetype="exe")
    )

    with pytest.raises(file_ingest.SlackFileIngestError, match="Unsupported Slack file type"):
        await file_ingest.ingest_slack_file(
            "F123",
            agent_id="MainAgent",
            conversation_id="conv-1",
            tenant="tenant-a",
            session=session,
            ingest_file_fn=lambda **_kwargs: pytest.fail("ingest_file should not be called"),
        )

    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_ingest_slack_file_rejects_oversized_metadata_before_download() -> None:
    session = _FakeSession(file_info=_files_info(size=MAX_ATTACHMENT_FILE_SIZE_BYTES + 1))

    with pytest.raises(file_ingest.SlackFileIngestError, match="too large"):
        await file_ingest.ingest_slack_file(
            "F123",
            agent_id="MainAgent",
            conversation_id="conv-1",
            tenant="tenant-a",
            session=session,
            ingest_file_fn=lambda **_kwargs: pytest.fail("ingest_file should not be called"),
        )

    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_ingest_slack_file_redacts_private_download_details_from_errors() -> None:
    class FailingDownloadSession(_FakeSession):
        async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            self.calls.append({"url": url, **kwargs})
            if url.endswith("/files.info"):
                return _FakeResponse(json_body=self.file_info)
            raise RuntimeError(
                "download failed url_private_download=https://files.slack.com/files-pri/T123-F123/report.txt "
                "Authorization: Bearer xoxb-secret"
            )

    session = FailingDownloadSession(file_info=_files_info())

    with pytest.raises(file_ingest.SlackFileIngestError) as exc_info:
        await file_ingest.ingest_slack_file(
            "F123",
            agent_id="MainAgent",
            conversation_id="conv-1",
            tenant="tenant-a",
            session=session,
            bearer_token="xoxb-secret",
            ingest_file_fn=lambda **_kwargs: pytest.fail("ingest_file should not be called"),
        )

    message = str(exc_info.value)
    assert "files.slack.com" not in message
    assert "xoxb-secret" not in message
    assert "Authorization: [REDACTED]" in message
