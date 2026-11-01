"""Content-neutral graph contracts for the native A2MDX diagram viewer."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DiagramIdentity = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
DiagramLabel = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]


class _DiagramValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DiagramNode(_DiagramValue):
    id: DiagramIdentity
    label: DiagramLabel
    description: str = Field(default="", max_length=1000)
    tone: Literal["neutral", "positive", "warning", "critical", "info"] = "neutral"


class DiagramEdge(_DiagramValue):
    id: DiagramIdentity
    source: DiagramIdentity
    target: DiagramIdentity
    label: str = Field(default="", max_length=80)
    directed: bool = True


class DiagramGraph(_DiagramValue):
    nodes: list[DiagramNode] = Field(max_length=100)
    edges: list[DiagramEdge] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_topology(self) -> DiagramGraph:
        identities = {node.id for node in self.nodes}
        if len(identities) != len(self.nodes):
            raise ValueError("Diagram node ids must be unique")
        if len({edge.id for edge in self.edges}) != len(self.edges):
            raise ValueError("Diagram edge ids must be unique")
        for edge in self.edges:
            if edge.source not in identities or edge.target not in identities:
                raise ValueError(f"Diagram edge '{edge.id}' references an unknown node")
        return self
