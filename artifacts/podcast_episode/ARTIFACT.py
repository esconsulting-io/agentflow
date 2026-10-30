from typing import Any, Literal

from pydantic import BaseModel, Field

from artifacts.podcast_episode.progress import PODCAST_EPISODE_PROGRESS_UPDATES
from framework.artifacts import ArtifactBackendActionRoute, StateAction, artifact


class PodcastSegment(BaseModel):
    speaker: Literal["A", "B"] = Field(description="Stable speaker id.")
    speaker_name: str = Field(description="Display name for the speaker.")
    text: str = Field(description="Narration text spoken by this speaker.")
    voice_id: str | None = Field(default=None, description="xAI voice id used for this segment.")


class PodcastEpisodeContent(BaseModel):
    title: str = Field(default="Podcast Episode", description="Short display title.")
    description: str | None = Field(default=None, description="Short episode description.")
    source_summary: str | None = Field(default=None, description="Optional summary of source material.")
    hosts: list[str] = Field(default_factory=list, description="Episode host names.")
    script: list[PodcastSegment] = Field(default_factory=list, description="Speaker-attributed transcript.")
    ai_disclosure: str = Field(default="AI-generated audio.", description="Disclosure shown with the audio.")
    audio_file_id: str | None = Field(default=None, description="Attachment id for the generated MP3.")
    audio_filename: str | None = Field(default=None, description="Generated MP3 filename.")
    audio_content_type: str = Field(default="audio/mpeg", description="Generated audio MIME type.")
    duration_seconds: float | None = Field(default=None, description="Generated audio duration in seconds.")
    size_bytes: int | None = Field(default=None, description="Generated audio size in bytes.")
    script_model: str | None = Field(default=None, description="Model used to write the script.")
    tts_provider: str = Field(default="xai", description="Speech provider used for audio generation.")
    voice_a_id: str | None = Field(default=None, description="xAI voice id used for host A.")
    voice_b_id: str | None = Field(default=None, description="xAI voice id used for host B.")


@artifact(
    required_skills=("podcast-production",),
    required_by_tools=("create_podcast_episode",),
    required_by_skills=("podcast-production",),
    artifact_type="podcast_episode",
    label="Podcast Episode",
    icon="waveform-lines",
    default_status="Ready",
    in_progress_status="Producing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=PodcastEpisodeContent,
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    stream_progress=True,
    stream_result=False,
    progress_updates=PODCAST_EPISODE_PROGRESS_UPDATES,
    backend_actions=("regenerate",),
    backend_action_routes={
        "regenerate": ArtifactBackendActionRoute(
            method="POST", path="/artifacts/{artifact_id}/podcast-episode/regenerate"
        )
    },
    server_managed_content_keys=(
        "audio_content_type",
        "audio_file_id",
        "audio_filename",
        "duration_seconds",
        "script_model",
        "size_bytes",
    ),
    llm_authored=False,
    export_formats=("mp3",),
    default_export_format="mp3",
    description="An inline-generated podcast episode with audio playback and a transcript. Produced by the podcast tool; the model never authors its XML.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Podcast Episode:**
    Generated inline by the podcast tool — the agent does not emit XML for this artifact.
    To attach the episode's MP3 to an outbound message, call `save_as_file(ref="<art_id>", format="mp3")` and pass the returned `{file_id, name}` into the message's attachments array.
    """
    title = str(content.get("title") or "Podcast Episode").strip() or "Podcast Episode"
    description = content.get("description")
    source_summary = content.get("source_summary")
    duration = content.get("duration_seconds")
    subtitle_parts = []
    if isinstance(duration, (int, float)) and duration > 0:
        minutes = max(1, round(float(duration) / 60))
        subtitle_parts.append(f"{minutes} min")
    if isinstance(description, str) and description.strip():
        subtitle_parts.append(description.strip())
    elif isinstance(source_summary, str) and source_summary.strip():
        subtitle_parts.append(source_summary.strip())

    script = content.get("script")
    preview = ""
    if isinstance(script, list):
        preview = " ".join(str(segment.get("text") or "") for segment in script if isinstance(segment, dict))
        preview = " ".join(preview.split())

    return {
        "title": title,
        "subtitle": " · ".join(subtitle_parts) if subtitle_parts else "Generated podcast episode",
        "content_preview": preview[:200],
    }
