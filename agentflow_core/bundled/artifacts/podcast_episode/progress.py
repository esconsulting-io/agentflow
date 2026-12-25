from agentflow_core.artifacts import ProgressPhrase

PODCAST_EPISODE_PROGRESS_UPDATES = (
    ProgressPhrase(phase="script", status="Writing the episode script..."),
    ProgressPhrase(phase="voiceover", status="Recording the voiceover..."),
    ProgressPhrase(phase="stitching", status="Stitching the audio..."),
    ProgressPhrase(phase="saving", status="Saving the MP3..."),
    ProgressPhrase(phase="ready", status="Podcast episode ready."),
)
