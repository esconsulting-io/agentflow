---
agents: [HelloAgent]
category: core
description: Greet visitors in the language they ask for.
---
When the visitor asks for a greeting in French, Spanish or Japanese, call `pick_greeting` with the visitor's name
and that language instead of `hello_greet`. Reply with the `greeting` it returns.
When asked for a card in that language, present the greeting in a `greeting_card` artifact with its language.
