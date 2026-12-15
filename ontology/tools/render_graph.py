"""Generate a standalone review browser from the public Ontology API."""
from __future__ import annotations

from argparse import ArgumentParser
import json
from pathlib import Path
from typing import Any

from ontology import Ontology, load_ontology


_TEMPLATE = Path(__file__).with_name("viewer.html")


def snapshot(graph: Ontology) -> dict[str, Any]:
    """Serialize immediate relationships only. The client walks paths as needed."""
    roots = graph.roots()
    ids = sorted(set(roots).union(*(graph.descendants(root) for root in roots)))
    nodes = [graph.get(node_id) for node_id in ids]
    return {
        "version": graph.version,
        "roots": roots,
        "nodes": [{"id": n.id, "name": n.name, "description": n.description,
                   "aliases": n.aliases, "parents": graph.parents(n.id)} for n in nodes],
    }


def build_html(graph: Ontology) -> str:
    # A TOML description may contain "</script>". Escape HTML-significant characters.
    payload = json.dumps(snapshot(graph), ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return _TEMPLATE.read_text(encoding="utf-8").replace("<!-- ONTOLOGY_DATA -->", payload, 1)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Optional local TOML snapshot")
    parser.add_argument("--out", type=Path, default=Path("scratch/ontology/graph.html"))
    args = parser.parse_args()
    graph = load_ontology(args.config)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(build_html(graph), encoding="utf-8", newline="\n")
    print(args.out.resolve())


if __name__ == "__main__":
    main()
