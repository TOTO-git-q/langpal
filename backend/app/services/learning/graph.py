"""Validation and lookup for the authored competency DAGs."""

from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

_GRAPH_DIR = Path(__file__).resolve().parents[2] / "data" / "curriculum"
_LANGUAGES = {"en", "ja"}
_CYCLE_MESSAGE = "Competency graph contains a cycle"

Strand = Literal["input", "output", "form", "fluency"]
Probability = Annotated[float, Field(ge=0, le=1)]
NonEmpty = Annotated[str, Field(min_length=1)]


class _GraphModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class BKT(_GraphModel):
    L0: Probability
    T: Probability
    G_rec: Probability
    G_prod: Probability
    s: Probability


class Node(_GraphModel):
    id: NonEmpty
    tier: Literal[1, 2, 3]
    domain: NonEmpty
    modality: NonEmpty
    title: NonEmpty
    desc: str
    error_bucket: NonEmpty
    tracks: list[NonEmpty]
    anchor_b: float
    bkt: BKT


class Edge(_GraphModel):
    parent: NonEmpty
    child: NonEmpty
    kind: Literal["requires", "encompasses"]
    fraction: Annotated[float, Field(gt=0, le=1)]


class ErrorBucket(_GraphModel):
    id: NonEmpty
    label: NonEmpty
    remedy_strand: Strand
    remedy_hint: NonEmpty


class LessonPrefix(_GraphModel):
    prefix: NonEmpty
    skill: NonEmpty


class Mappings(_GraphModel):
    reading_types: dict[NonEmpty, NonEmpty]
    listening_types: dict[NonEmpty, NonEmpty]
    listening_causes: dict[NonEmpty, NonEmpty]
    lesson_prefixes: list[LessonPrefix]


class SkillGraph(_GraphModel):
    version: Annotated[int, Field(ge=1)]
    language: Literal["en", "ja"]
    nodes: list[Node]
    edges: list[Edge]
    error_buckets: list[ErrorBucket]
    mappings: Mappings

    @model_validator(mode="after")
    def validate_references(self) -> "SkillGraph":
        node_ids = {node.id for node in self.nodes}
        bucket_ids = {bucket.id for bucket in self.error_buckets}
        if len(node_ids) != len(self.nodes):
            raise ValueError("Duplicate competency ID")
        if len(bucket_ids) != len(self.error_buckets):
            raise ValueError("Duplicate error bucket ID")
        if any(node.error_bucket not in bucket_ids for node in self.nodes):
            raise ValueError("Node references an unknown error bucket")

        children: dict[str, list[str]] = {ident: [] for ident in node_ids}
        incoming = dict.fromkeys(node_ids, 0)
        for edge in self.edges:
            if edge.parent not in node_ids or edge.child not in node_ids:
                raise ValueError(f"Edge references an unknown competency: {edge.parent} -> {edge.child}")
            children[edge.parent].append(edge.child)
            incoming[edge.child] += 1

        ready = deque(ident for ident, count in incoming.items() if count == 0)
        visited = 0
        while ready:
            parent = ready.popleft()
            visited += 1
            for child in children[parent]:
                incoming[child] -= 1
                if incoming[child] == 0:
                    ready.append(child)
        if visited != len(node_ids):
            raise PydanticCustomError("competency_cycle", _CYCLE_MESSAGE)

        mappings = self.mappings
        prefixes = {entry.prefix: entry.skill for entry in mappings.lesson_prefixes}
        if len(prefixes) != len(mappings.lesson_prefixes):
            raise ValueError("Duplicate lesson prefix")
        mapped_nodes = set(prefixes.values()) | set(mappings.reading_types.values()) | set(mappings.listening_types.values())
        if mapped_nodes - node_ids:
            raise ValueError("Mapping references an unknown competency")
        if set(mappings.listening_causes.values()) - bucket_ids:
            raise ValueError("Listening cause references an unknown error bucket")
        return self


@lru_cache(maxsize=None)
def load_graph(language: str) -> SkillGraph | None:
    if language not in _LANGUAGES:
        return None
    path = _GRAPH_DIR / f"graph_{language}.json"
    try:
        graph = SkillGraph.model_validate_json(path.read_bytes())
    except ValidationError as error:
        if any(issue["type"] == "competency_cycle" for issue in error.errors()):
            raise ValueError(_CYCLE_MESSAGE) from None
        raise
    if graph.language != language:
        raise ValueError(f"Competency graph language does not match {language}")
    return graph


def reload() -> None:
    load_graph.cache_clear()


def prerequisites(graph: SkillGraph, skill_id: str, *, only_requires: bool = False) -> list[Edge]:
    return [edge for edge in graph.edges
            if edge.parent == skill_id and (not only_requires or edge.kind == "requires")]


def dependents(graph: SkillGraph, skill_id: str) -> list[Edge]:
    return [edge for edge in graph.edges if edge.child == skill_id]


def resolve_lesson_skill(language: str, lesson_id: str) -> str | None:
    graph = load_graph(language)
    if graph is None:
        return None
    entry = max((entry for entry in graph.mappings.lesson_prefixes if lesson_id.startswith(entry.prefix)),
                key=lambda entry: len(entry.prefix), default=None)
    return entry.skill if entry else None


def resolve_type_skill(language: str, channel: str, item_type: str) -> str | None:
    graph = load_graph(language)
    if graph is None:
        return None
    if channel == "reading":
        return graph.mappings.reading_types.get(item_type)
    if channel == "listening":
        return graph.mappings.listening_types.get(item_type)
    return None


def resolve_cause_bucket(language: str, cause: str) -> str | None:
    graph = load_graph(language)
    return graph.mappings.listening_causes.get(cause) if graph else None


def track_nodes(graph: SkillGraph, track: str, *, blend_everyday: bool = True) -> list[Node]:
    if track in {"en-everyday", "ja-everyday"}:
        track = "everyday"
    return [node for node in graph.nodes if track in node.tracks or (blend_everyday and "everyday" in node.tracks)]
