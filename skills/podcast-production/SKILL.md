---
description: Produce a short AI-generated podcast episode from a brief or source material. Use when the user asks for an audio recap, podcast, spoken briefing, explainer, narrative summary, or listenable version of content.
agents:
  - MainAgent
tags:
  - audio
  - podcast
  - briefing
required_artifacts:
  - podcast_episode
---

# Podcast Production

Write concise, useful two-host podcast episodes as a `<podcast_episode>` artifact. Load its spec with `load_artifact_spec("podcast_episode")` for the exact tag contract. You write the script; after the tag is saved the server records xAI text-to-speech audio for each turn, stitches the MP3 and stores it as a scoped attachment. Recording continues after your response ends and the episode card shows its progress, so tell the user the audio is being recorded rather than that it is ready.

Use this skill when the user wants:
- A listenable recap of account activity, research, meeting notes, a report, or a decision.
- A short explainer that feels more conversational than a written memo.
- A briefing they can play or download.

Do not use it when the user only wants written copy, a visual HTML canvas, a long-form edited show, RSS publishing, or voice cloning.

## Before Writing

Gather only the facts the episode needs: the listener goal, the relevant records, research or notes, and the takeaway. Pick a length of 2-4 minutes unless the user asks for depth (at most 10), at about 135 spoken words per minute. Audio is always xAI TTS.

## Choosing Voices

Set `voice_a_id`/`voice_b_id` deliberately from the episode style. The five xAI built-ins are `eve` (energetic/upbeat), `ara` (warm/friendly), `rex` (confident/clear), `sal` (smooth/balanced), and `leo` (authoritative/strong); valid 8-character xAI custom voice ids also work. Pick two contrasting timbres so the hosts stay distinguishable.

- Executive or analytical briefing: authoritative + clear, e.g. `leo` + `rex`.
- Warm customer-friendly recap: warm + balanced, e.g. `ara` + `sal`.
- Energetic explainer: energetic + confident, e.g. `eve` + `rex`.

When no style signal exists, use the default of `ara` (host A) + `rex` (host B).

## Script Quality

- Lead with the point: the listener should know the takeaway within the first two turns.
- Keep turns short and spoken, written as someone would say them aloud.
- Ground every claim in the gathered facts and say why each one matters. Never invent data or pad with banter.
- Use speech tags sparingly and end with a useful wrap-up, not a promo.

## After Saving

A saved episode's script, hosts, voices and language cannot be revised; write a new episode for a different script. The user can change voices from the episode card.

If the user asks to attach the recorded MP3 to an email or Slack draft, call:

```text
save_as_file(ref="<podcast artifact id>", format="mp3")
```
