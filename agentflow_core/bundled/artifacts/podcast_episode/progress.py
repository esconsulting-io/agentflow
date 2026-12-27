from agentflow_core.artifacts import ProgressPhrase

PODCAST_EPISODE_PROGRESS_UPDATES = (
    ProgressPhrase(phase="script", status="Writing"),
    ProgressPhrase(phase="voiceover", status="Recording"),
    ProgressPhrase(phase="stitching", status="Mixing"),
    ProgressPhrase(phase="saving", status="Saving"),
    ProgressPhrase(phase="ready", status="Ready"),
)
