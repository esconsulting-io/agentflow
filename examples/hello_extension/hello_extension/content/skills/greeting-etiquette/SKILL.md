---
agents: [HelloAgent]
description: How to greet someone formally or informally, by language. Load when the user asks for a formal greeting.
tags:
  - example-skill
required_tools: [pick_greeting]
---

# Greeting etiquette

Use this playbook when the user asks for a formal greeting.

1. Call `pick_greeting` for the requested language.
2. For a formal greeting, add the person's title before their name when the user gave one ("Bonjour, Dr Martin!").
3. Keep the reply to the greeting itself.
