"""Load an immutable graph of financial concepts from local TOML."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import tomllib
from types import MappingProxyType
import unicodedata


_DEFAULT = Path(__file__).with_name("nodes.toml")
_ID = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_FIELDS = {"name", "description", "parents", "aliases"}
_REQUIRED = _FIELDS - {"aliases"}


class OntologyConfigError(ValueError):
    """The local configuration cannot define a valid concept graph."""


@dataclass(frozen=True, slots=True)
class Concept:
    id: str
    name: str
    aliases: tuple[str, ...]
    description: str
    parents: tuple[str, ...]


def _key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not _key(value):
        raise OntologyConfigError(f"{label} must be a nonblank string")
    return unicodedata.normalize("NFC", value.strip())


def _strings(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise OntologyConfigError(f"{label} must be an array of strings")
    return tuple(_text(item, f"{label}[{i}]") for i, item in enumerate(value))


def _validate_cycles(nodes: Mapping[str, Concept]) -> None:
    closed: set[str] = set()
    active: dict[str, int] = {}
    for start in nodes:
        if start in closed:
            continue
        path = [start]
        active[start] = 0
        stack = [iter(nodes[start].parents)]
        while stack:
            parent = next(stack[-1], None)
            if parent is None:
                finished = path.pop()
                del active[finished]
                closed.add(finished)
                stack.pop()
            elif parent in active:
                cycle = " -> ".join((*path[active[parent]:], parent))
                raise OntologyConfigError(f"classification cycle: {cycle}")
            elif parent not in closed:
                active[parent] = len(path)
                path.append(parent)
                stack.append(iter(nodes[parent].parents))


@dataclass(frozen=True, slots=True, init=False)
class Ontology:
    """Read-only concept graph, with edges directed child → direct parent."""

    _nodes: Mapping[str, Concept]
    _parents: Mapping[str, tuple[str, ...]]
    _children: Mapping[str, tuple[str, ...]]
    _names: Mapping[str, str]
    _roots: tuple[str, ...]
    version: str

    def __init__(self, config: Mapping[str, object]) -> None:
        if not config:
            raise OntologyConfigError("configuration must declare at least one node")
        nodes: dict[str, Concept] = {}
        names: dict[str, str] = {}
        for node_id, raw in sorted(config.items()):
            if not _ID.fullmatch(node_id):
                raise OntologyConfigError(f"invalid node ID: {node_id!r}")
            if not isinstance(raw, dict):
                raise OntologyConfigError(f"{node_id}: expected a node table")
            unknown = raw.keys() - _FIELDS
            missing = _REQUIRED - raw.keys()
            if unknown or missing:
                raise OntologyConfigError(
                    f"{node_id}: unknown fields {sorted(unknown)}; missing fields {sorted(missing)}"
                )
            name = _text(raw["name"], f"{node_id}.name")
            description = _text(raw["description"], f"{node_id}.description")
            aliases = _strings(raw.get("aliases", []), f"{node_id}.aliases")
            parents = _strings(raw["parents"], f"{node_id}.parents")
            if any(not _ID.fullmatch(parent) for parent in raw["parents"]):
                raise OntologyConfigError(f"{node_id}: invalid parent ID")
            if len(set(parents)) != len(parents):
                raise OntologyConfigError(f"{node_id}: duplicate parent")
            if node_id in parents:
                raise OntologyConfigError(f"{node_id}: self-reference")
            if len({_key(alias) for alias in aliases}) != len(aliases):
                raise OntologyConfigError(f"{node_id}: duplicate normalized alias")
            for term in (node_id, name, *aliases):
                term_key = _key(term)
                prior = names.get(term_key)
                if prior is not None and prior != node_id:
                    raise OntologyConfigError(
                        f"normalized name conflict {term_key!r}: {prior} and {node_id}"
                    )
                names[term_key] = node_id
            nodes[node_id] = Concept(node_id, name, tuple(sorted(aliases, key=_key)),
                                     description, tuple(sorted(parents)))
        children: dict[str, list[str]] = {node_id: [] for node_id in nodes}
        for node in nodes.values():
            for parent in node.parents:
                if parent not in nodes:
                    raise OntologyConfigError(f"{node.id}: unknown parent {parent!r}")
                children[parent].append(node.id)
        _validate_cycles(nodes)
        payload = [{"id": n.id, "name": n.name, "aliases": n.aliases,
                    "description": n.description, "parents": n.parents} for n in nodes.values()]
        canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        object.__setattr__(self, "_nodes", MappingProxyType(nodes))
        object.__setattr__(self, "_parents", MappingProxyType({n.id: n.parents for n in nodes.values()}))
        object.__setattr__(self, "_children", MappingProxyType({k: tuple(v) for k, v in children.items()}))
        object.__setattr__(self, "_names", MappingProxyType(names))
        object.__setattr__(self, "_roots", tuple(n.id for n in nodes.values() if not n.parents))
        object.__setattr__(self, "version", sha256(canonical.encode("utf-8")).hexdigest())

    def get(self, node_id: str) -> Concept:
        """Get a concept by exact canonical ID; unknown IDs raise KeyError."""
        if not isinstance(node_id, str):
            raise TypeError("node ID must be a string")
        return self._nodes[node_id]

    def roots(self) -> tuple[str, ...]:
        return self._roots

    def parents(self, node_id: str) -> tuple[str, ...]:
        return self.get(node_id).parents

    def children(self, node_id: str) -> tuple[str, ...]:
        return self._children[self.get(node_id).id]

    @staticmethod
    def _walk(seeds: Iterable[str], links: Mapping[str, tuple[str, ...]]) -> set[str]:
        seen: set[str] = set()
        pending = list(seeds)
        while pending:
            node_id = pending.pop()
            if node_id not in seen:
                seen.add(node_id)
                pending.extend(links[node_id])
        return seen

    def ancestors(self, node_id: str) -> tuple[str, ...]:
        return tuple(x for x in self.expand((node_id,)) if x != node_id)

    def descendants(self, node_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._walk(self.children(node_id), self._children)))

    def expand(self, node_ids: Iterable[str]) -> tuple[str, ...]:
        """Return direct IDs plus all ancestors, deduplicated and sorted by ID."""
        if isinstance(node_ids, str):
            raise TypeError("expand expects an iterable of node IDs, not a string")
        seeds = [self.get(node_id).id for node_id in node_ids]
        return tuple(sorted(self._walk(seeds, self._parents)))

    def resolve(self, name: str) -> str | None:
        """Resolve a name, alias or ID exactly after normalization; no fuzzy match."""
        if not isinstance(name, str):
            raise TypeError("name must be a string")
        key = _key(name)
        if not key:
            raise ValueError("name must not be blank")
        return self._names.get(key)


def load_ontology(path: str | Path | None = None) -> Ontology:
    """Read and validate a local snapshot. No file is read on module import."""
    source = _DEFAULT if path is None else Path(path)
    try:
        with source.open("rb") as f:
            return Ontology(tomllib.load(f))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OntologyConfigError) as exc:
        raise OntologyConfigError(f"{source}: {exc}") from exc
