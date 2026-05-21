---
description: Produce a short AI-generated podcast episode from a brief or source material. Use when the user asks for an audio recap, podcast, spoken briefing, explainer, narrative summary, or listenable version of content.
agents:
  - MainAgent
tags:
  - audio
  - podcast
  - briefing
---

# Podcast Production

Create concise, useful podcast episodes with `create_podcast_episode`. The tool writes a two-host script, generates xAI text-to-speech audio, stores the MP3 as a scoped attachment, and renders an inline player with transcript in chat.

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
- `voice_a_id` / `voice_b_id`: optional xAI voices for each host. Built-ins are `eve`, `ara`, `rex`, `sal`, and `leo`.

Default script model is `xai/grok-4.3`, but the tool can use any supported tenant-available text model for script generation. Audio generation is always xAI TTS in v1.
Default voices are `ara` for host A and `rex` for host B. xAI built-ins: `eve` is energetic/upbeat, `ara` is warm/friendly, `rex` is confident/clear, `sal` is smooth/balanced, and `leo` is authoritative/strong. Valid 8-character xAI custom voice ids also work when provided directly.

## Script Quality Bar

Make the script sound spoken, not like an article read aloud.

- Start with the point of the episode within the first two turns.
- Keep turns short and natural.
- Use specific facts from the source context.
- Explain why the facts matter.
- Avoid fake certainty, invented data, filler banter, timestamps, markdown, and music cues.
- Use xAI speech tags sparingly: `[pause]`, `[laugh]`, `<soft>...</soft>`, `<slow>...</slow>`.
- Include an AI-generated audio disclosure through the tool output.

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

If the user asks to attach the generated MP3 to an email or Slack draft, call:

```text
save_as_file(ref="<podcast artifact id>", format="mp3")
```
