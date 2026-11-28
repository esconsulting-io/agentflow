from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from artifacts.podcast_episode.audio import (
    DEFAULT_LANGUAGE,
    DEFAULT_VOICE_A,
    DEFAULT_VOICE_B,
    LANGUAGE_CODE_PATTERN,
    MAX_SCRIPT_SEGMENTS,
    MAX_SCRIPT_TOTAL_CHARS,
    MAX_TTS_SEGMENT_CHARS,
    UNSUPPORTED_VOICE_MESSAGE,
    XAI_TTS_VOICES,
    is_supported_voice_id,
    record_authored_episode_audio,
)
from artifacts.podcast_episode.progress import PODCAST_EPISODE_PROGRESS_UPDATES
from framework.artifacts import ArtifactBackendActionRoute, StateAction, artifact
from framework.artifacts.generation_errors import AuthoredArtifactValidationError


class PodcastSegment(BaseModel):
    speaker: Literal["A", "B"] = Field(description="Host A or host B.")
    speaker_name: str | None = Field(default=None, description="Host name; set by the server from hosts.")
    text: str = Field(min_length=1, max_length=MAX_TTS_SEGMENT_CHARS, description="Words this host speaks aloud.")
    voice_id: str | None = Field(default=None, description="xAI voice; set by the server from the host's voice.")


class PodcastEpisodeContent(BaseModel):
    title: str = Field(default="Podcast Episode", description="Short display title.")
    description: str | None = Field(default=None, description="One sentence on what listeners will learn.")
    source_summary: str | None = Field(default=None, description="Optional summary of source material.")
    hosts: list[str] = Field(min_length=2, max_length=2, description="The two host names, host A first.")
    script: list[PodcastSegment] = Field(
        min_length=2, max_length=MAX_SCRIPT_SEGMENTS, description="Speaker-attributed transcript."
    )
    ai_disclosure: str = Field(default="AI-generated audio.", description="Disclosure shown with the audio.")
    language: str = Field(
        default=DEFAULT_LANGUAGE, pattern=LANGUAGE_CODE_PATTERN.pattern, description="BCP-47 language of the speech."
    )
    voice_a_id: str = Field(default=DEFAULT_VOICE_A, description="xAI voice id for host A.")
    voice_b_id: str = Field(default=DEFAULT_VOICE_B, description="xAI voice id for host B.")
    audio_file_id: str | None = Field(default=None, description="Attachment id for the generated MP3.")
    audio_filename: str | None = Field(default=None, description="Generated MP3 filename.")
    audio_content_type: str = Field(default="audio/mpeg", description="Generated audio MIME type.")
    duration_seconds: float | None = Field(default=None, description="Generated audio duration in seconds.")
    size_bytes: int | None = Field(default=None, description="Generated audio size in bytes.")
    script_model: str | None = Field(default=None, description="Model that wrote the script of an earlier episode.")
    tts_provider: str = Field(default="xai", description="Speech provider used for audio generation.")

    @field_validator("hosts")
    @classmethod
    def _hosts_are_named(cls, hosts: list[str]) -> list[str]:
        if not all(host.strip() for host in hosts):
            raise ValueError("hosts must be two non-empty names")
        return [host.strip() for host in hosts]

    @field_validator("voice_a_id", "voice_b_id")
    @classmethod
    def _voice_is_supported(cls, value: str) -> str:
        if not is_supported_voice_id(value):
            raise ValueError(UNSUPPORTED_VOICE_MESSAGE)
        return value

    @model_validator(mode="after")
    def _attribute_segments(self) -> "PodcastEpisodeContent":
        if sum(len(segment.text) for segment in self.script) > MAX_SCRIPT_TOTAL_CHARS:
            raise ValueError(f"script exceeds {MAX_SCRIPT_TOTAL_CHARS:,} characters in total")
        voices = {"A": self.voice_a_id, "B": self.voice_b_id}
        names = {"A": self.hosts[0], "B": self.hosts[1]}
        for segment in self.script:
            segment.speaker_name = names[segment.speaker]
            segment.voice_id = voices[segment.speaker]
        return self


_RECORDED_FIELDS = ("hosts", "language", "voice_a_id", "voice_b_id")


def _spoken_turns(content: dict[str, Any]) -> list[tuple[Any, Any]]:
    script = content.get("script")
    if not isinstance(script, list):
        return []
    return [(turn.get("speaker"), turn.get("text")) for turn in script if isinstance(turn, dict)]


async def _keep_recorded_script(
    content: dict[str, Any], previous: dict[str, Any] | None, _author: Any
) -> dict[str, Any]:
    """A revision may change the episode's text fields, never what its audio was recorded from."""
    if previous is None:
        return content
    changed = [field for field in _RECORDED_FIELDS if field in content and content[field] != previous.get(field)]
    if "script" in content and _spoken_turns(content) != _spoken_turns(previous):
        changed.append("script")
    if changed:
        raise AuthoredArtifactValidationError(
            f"A recorded podcast episode's {', '.join(changed)} cannot be revised. Author a new "
            "<podcast_episode> for a different script; the user changes voices from the episode card."
        )
    return content


_VOICE_LINES = "\n".join(f"- `{voice.id}`: {voice.description}" for voice in XAI_TTS_VOICES)

PODCAST_EPISODE_SPEC = f"""**Podcast Episode:**
A short two-host audio episode. You write the script; after the tag closes the
server records each turn with xAI text-to-speech, stitches the MP3 and shows a
player with the transcript. Recording takes a few minutes and continues after
your response ends; the episode card shows its progress and any failure.

Author the episode in your response as one complete tag whose body is a JSON object:
`<podcast_episode>{{"title": "...", "description": "...", "hosts": ["Maya", "Noah"],
"script": [{{"speaker": "A", "text": "..."}}, {{"speaker": "B", "text": "..."}}],
"voice_a_id": "ara", "voice_b_id": "rex", "language": "en"}}</podcast_episode>`

Fields:
- `hosts` (required): exactly two short host names, host A first.
- `script` (required): 2-{MAX_SCRIPT_SEGMENTS} ordered turns, each `{{"speaker": "A" | "B", "text": "..."}}`;
  at most {MAX_TTS_SEGMENT_CHARS:,} characters per turn and {MAX_SCRIPT_TOTAL_CHARS:,} in total.
- `title`, `description` (one sentence on what listeners learn), `source_summary`, `ai_disclosure`: optional text.
- `voice_a_id`, `voice_b_id`: a built-in voice below or an 8-character xAI custom voice id
  (defaults `{DEFAULT_VOICE_A}` and `{DEFAULT_VOICE_B}`). Pick two contrasting timbres.
- `language`: BCP-47 code such as `en` or `en-US` (default `{DEFAULT_LANGUAGE}`).
The audio fields (`audio_*`, `duration_seconds`, `size_bytes`) are set by the server; never write them.

Voices:
{_VOICE_LINES}

Script:
- About 135 spoken words per minute; prefer 2-4 minutes unless the user asks for depth, never more than 10.
- Lead with the point: state what the listener should take away within the first two turns.
- Keep turns short and spoken: what a person says aloud, not a paragraph read from a page.
- Ground every claim in the source material, cite specific facts and say why each matters. Do not invent
  data, manufacture certainty or pad with filler banter.
- Use xAI speech tags sparingly: [pause], [laugh], <soft>...</soft>, <slow>...</slow>.
- No stage directions, markdown, music cues, timestamps, citations or sound effects. End with a useful
  wrap-up, not a promo.

Say the audio is being recorded, never that it is ready. A saved episode's script, hosts, voices and
language cannot be revised: author a new episode for a different script. The user changes voices from
the episode card.
To attach the recorded MP3 to an outbound message, call `save_as_file(ref="<art_id>", format="mp3")`
and pass the returned `{{file_id, name}}` into the message's attachments array.
"""


@artifact(
    required_skills=("podcast-production",),
    name="podcast_episode",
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
    authored_content_preparer=_keep_recorded_script,
    after_create=record_authored_episode_audio,
    export_formats=("mp3",),
    default_export_format="mp3",
    description=(
        "A short two-host podcast episode: you write the script and the server records its MP3 audio. "
        "Use for an audio recap, spoken briefing or explainer of up to 10 minutes."
    ),
    spec=PODCAST_EPISODE_SPEC,
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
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
        "preview": preview[:200],
    }
