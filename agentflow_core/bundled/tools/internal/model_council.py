"""Public import facade; discovery does not activate an unselected contribution."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.first_party.model_council.tool import model_council

__all__ = ["model_council"]


def __getattr__(name: str):
    if name == "model_council":
        from agentflow_core.first_party.model_council.tool import (  # noqa: PLC0415  # LAYER-1[public-export]: tool discovery must not register an unselected Model Council tool
            model_council,
        )

        return model_council
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
