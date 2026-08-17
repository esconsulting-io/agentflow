---
description: Produce a short AI-generated podcast episode from a brief or source material. Use when the user asks for an audio recap, podcast, spoken briefing, explainer, narrative summary, or listenable version of content.
agents:
  - MainAgent
tags:
  - audio
  - podcast
  - briefing
required_tools:
  - create_podcast_episode
---

# Podcast Production

Create concise, useful podcast episodes with `create_podcast_episode`. The tool writes a two-host script, generates xAI text-to-speech audio, stores the MP3 as a scoped attachment, and returns its ID in `artifact_ids`.

Use this skill when the user wants:
- A listenable recap of account activity, research, meeting notes, a report, or a decision.
- A short explainer that feels more conversational than a written memo.
- A briefing they can play or download.

Do not use it when the user only wants written copy, a visual HTML canvas, a long-form edited show, RSS publishing, or voice cloning.

## Inputs To Prepare

Before calling the tool, gather only the context needed for a focused episode.

- `brief`: the listener goal and topic.
- `source_context`: compact facts, notes, records, or research the script must reflect.
- `title`: optional, short, human-readable.
- `duration_minutes`: 2-10 minutes. Prefer 2-4 minutes unless the user asks for depth.
- `style_instruction`: optional tone, e.g. executive briefing, customer-friendly recap, analytical explainer.
- `script_model`: optional supported model id. Leave blank unless the user asks for a specific model.
- `voice_a_id` / `voice_b_id`: optional xAI voices for each host (see Choosing Voices).

Default script model is `xai/grok-4.3`, but the tool can use any supported tenant-available text model for script generation. Audio generation is always xAI TTS in v1.

## Choosing Voices

Set `voice_a_id`/`voice_b_id` deliberately from the episode style. The five xAI built-ins are `eve` (energetic/upbeat), `ara` (warm/friendly), `rex` (confident/clear), `sal` (smooth/balanced), and `leo` (authoritative/strong); valid 8-character xAI custom voice ids also work. Pick two contrasting timbres so the hosts stay distinguishable.

- Executive or analytical briefing: authoritative + clear, e.g. `leo` + `rex`.
- Warm customer-friendly recap: warm + balanced, e.g. `ara` + `sal`.
- Energetic explainer: energetic + confident, e.g. `eve` + `rex`.

When no style signal exists, use the sensible default of `ara` (host A) + `rex` (host B).

## Script Quality

The tool enforces the script-quality bar (lead with the point, short spoken turns, source-grounded facts with their stakes, no invented data or filler, sparing speech tags, AI-generated disclosure). Your job is to hand it tight inputs: a focused `brief`, compact `source_context`, and a clear `style_instruction` so it has a real point to lead with.

## Recommended Call Pattern

Use a short brief and compact source context:

```text
create_podcast_episode(
  brief="Create a 3-minute executive audio briefing on Acme's renewal posture and next best actions.",
  source_context="<only the relevant account facts, activity, risks, and recommendations>",
  title="Acme Renewal Briefing",
  duration_minutes=3,
  style_instruction="Crisp executive briefing. Conversational, but not chatty."
)
```

Include `<artifact ref="RETURNED_ID" />` in the response to show the episode, using the ID returned in `artifact_ids`.

If the user asks to attach the generated MP3 to an email or Slack draft, call:

```text
save_as_file(ref="<podcast artifact id>", format="mp3")
```
