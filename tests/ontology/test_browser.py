"""Developer browser serialization uses only the public concept snapshot."""
import json

from ontology import Ontology
from ontology.tools.render_graph import build_html, snapshot


def _node(name, parents=()):
    return {"name": name, "parents": list(parents), "description": "A </script> B & C"}


def test_browser_embeds_multi_parent_snapshot_without_transitive_edges_or_paths():
    graph = Ontology({"left": _node("左"), "right": _node("右"),
                      "detail": _node("细分", ("right", "left"))})
    payload = snapshot(graph)
    assert payload["roots"] == ("left", "right")
    assert len(payload["nodes"]) == 3
    assert payload["nodes"][0]["parents"] == ("left", "right")
    assert set(payload["nodes"][0]) == {"id", "name", "description", "parents", "aliases"}
    page = build_html(graph)
    assert page.count("</script>") == 2 and "<!-- ONTOLOGY_DATA -->" not in page
    raw = page.split('<script id="ontology-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    assert json.loads(raw) == json.loads(json.dumps(payload))
    assert "细分" in page and "<script src=" not in page and "<link rel=" not in page
