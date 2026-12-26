---
agents: [HelloAgent]
description: How to greet someone formally in French, Spanish or Japanese. Load when the user asks for a formal greeting in another language.
tags:
  - example-skill
required_tools: [pick_greeting]
---

# Greeting etiquette

Use this playbook when the user asks for a formal greeting in a language other than English.

1. Call `pick_greeting` for the requested language.
2. Add the person's title before their name when the user gave one ("Bonjour, Dr Martin!"). Never guess a title.
3. Keep the reply to the greeting itself.
