"""Example addition: a second tool that greets in the language the visitor asks for."""

from typing import Literal

from agentflow_core.extensions.api.tools import tool

PICK_GREETING = "pick_greeting"
_GREETINGS = {"english": "Hello", "french": "Bonjour", "spanish": "Hola", "japanese": "Konnichiwa"}


@tool(
    name=PICK_GREETING,
    label="Pick greeting",
    description="Return the greeting word for a language and the greeting for a named person.",
    tags=["example", "greeting"],
    group="Hello extension",
    icon="chat",
)
async def pick_greeting(person: str, language: Literal["english", "french", "spanish", "japanese"]) -> dict[str, str]:
    """Return the greeting for ``person`` in ``language``.

    Args:
        person: Name of the person to greet.
        language: Language of the greeting.

    Returns:
        The greeting word and the full greeting.
    """
    word = _GREETINGS[language]
    return {"language": language, "word": word, "greeting": f"{word}, {person}!"}
