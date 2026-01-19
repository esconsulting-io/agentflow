"""
UI-facing formatting helpers.

Kept separate from app wiring to avoid bloating the ASGI entrypoint.
"""


def format_model_display_name(model_name: str, provider: str) -> str:
    """Format model name for proper display."""
    if provider == "openai":
        # Handle OpenAI model naming specifically
        if model_name == "gpt-4o":
            return "GPT-4o"
        elif model_name == "gpt-4o-mini":
            return "GPT-4o mini"
        elif model_name.startswith("gpt-4"):
            return (
                model_name.replace("gpt-", "GPT-")
                .replace("-", " ")
                .replace("turbo", "Turbo")
                .replace("vision", "Vision")
                .replace("preview", "Preview")
            )
        elif model_name.startswith("gpt-3.5"):
            return (
                model_name.replace("gpt-", "GPT-")
                .replace("-", " ")
                .replace("turbo", "Turbo")
                .replace("instruct", "Instruct")
            )
        elif model_name.startswith("gpt-"):
            return (
                model_name.replace("gpt-", "GPT-")
                .replace("-", " ")
                .replace("turbo", "Turbo")
                .replace("vision", "Vision")
                .replace("preview", "Preview")
                .replace("instruct", "Instruct")
            )
        elif model_name == "o3":
            return "o3"
        elif model_name == "o4-mini":
            return "o4-mini"
        else:
            # Fallback for other OpenAI models
            return model_name.replace("-", " ").title()
    elif provider == "xai":
        # XAI Grok models
        return model_name.replace("grok-", "Grok ").title()
    elif provider == "anthropic":
        # Anthropic Claude models
        return model_name.replace("claude-", "Claude ").replace("-", " ").title()
    elif provider == "gemini":
        # Google Gemini models
        return model_name.replace("gemini-", "Gemini ").replace("-", " ").title()
    elif provider == "groq":
        # Groq models
        return model_name.replace("-", " ").upper()
    elif provider == "together_ai":
        # Together AI models
        return model_name.replace("-", " ").title()
    elif provider == "ollama":
        # Ollama models
        return model_name.title()
    else:
        # Default formatting
        return model_name.replace("-", " ").title()


