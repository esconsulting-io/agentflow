"""Council models: the chat models a deliberation panel (``model_council``, ``model_election``) seats, one per member.

A call names its members' models in a ``models`` argument (:data:`CouncilModels`). A call that leaves ``models`` unset
seats the workspace's default council models (:class:`WorkspaceDefaultCouncilModels`): all of them, or the first
``council_size`` when the call sets one. The default is an ordered list every tenant keeps in
``tenant_config.default_council_models``, which a tenant admin reads through ``GET /api/v1/llm/config`` and
replaces through ``PUT /api/v1/llm/config/council-default``. Either way every seated model is used exactly once.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import AfterValidator, Field, TypeAdapter

from framework.llm.model_registry import JsonSchemaModelArgument

COUNCIL_SIZE_MIN = 2
COUNCIL_SIZE_MAX = 5


def _require_distinct(models: list[str]) -> list[str]:
    repeated = sorted({model for model in models if models.count(model) > 1})
    if repeated:
        raise ValueError(f"council models must be distinct; repeated: {', '.join(repeated)}")
    return models


# 2-5 distinct registered chat models that produce strict JSON Schema, one per member in seat order. The agent-facing
# schema lists plain strings, never the catalog.
CouncilModels = Annotated[
    list[JsonSchemaModelArgument],
    Field(min_length=COUNCIL_SIZE_MIN, max_length=COUNCIL_SIZE_MAX),
    AfterValidator(_require_distinct),
]

_COUNCIL_MODELS = TypeAdapter(CouncilModels)


def validate_council_models(models: object) -> tuple[str, ...]:
    """Return ``models`` as a council model list.

    Raises:
        ValueError: ``models`` is not a list of 2-5 distinct registered chat models that produce strict JSON Schema.
    """
    return tuple(_COUNCIL_MODELS.validate_python(models))


@dataclass(frozen=True, slots=True)
class WorkspaceDefaultCouncilModels:
    """Metadata on a :data:`CouncilModels` tool argument: a call that leaves the argument unset seats the workspace
    default council models in list order, the whole list when the call's ``size_argument`` is unset too, else the
    first ``size_argument`` of them. The framework fills the seated list into the call before it runs."""

    size_argument: str

    def seat(self, default_council_models: Sequence[str], arguments: Mapping[str, Any]) -> list[str]:
        """The models an unset argument seats for a call with ``arguments``.

        Raises:
            ValueError: The size argument is not a council size, the workspace list holds fewer models than it asks
                for, or (with no size) the workspace list is not a council size itself.
        """
        size = arguments.get(self.size_argument)
        if size is None:
            if len(default_council_models) < COUNCIL_SIZE_MIN:
                raise ValueError(
                    f"The workspace default council list has {len(default_council_models)} models; a council needs "
                    f"at least {COUNCIL_SIZE_MIN}. A workspace admin must set default council models."
                )
            if len(default_council_models) > COUNCIL_SIZE_MAX:
                raise ValueError(
                    f"The workspace default council list has {len(default_council_models)} models; a council seats "
                    f"at most {COUNCIL_SIZE_MAX}. A workspace admin must set default council models."
                )
            return list(default_council_models)
        if isinstance(size, bool) or not isinstance(size, int) or not COUNCIL_SIZE_MIN <= size <= COUNCIL_SIZE_MAX:
            raise ValueError(
                f"{self.size_argument} must be an integer between {COUNCIL_SIZE_MIN} and {COUNCIL_SIZE_MAX}."
            )
        if size > len(default_council_models):
            raise ValueError(
                f"{self.size_argument} {size} needs {size} models, but the workspace's default council models list "
                f"{len(default_council_models)}: {', '.join(default_council_models)}. Pass models, or lower "
                f"{self.size_argument}."
            )
        return list(default_council_models[:size])
