"""Offline contract tests for the public ontology module."""
from dataclasses import FrozenInstanceError
from pathlib import Path
import ast
import json
import tempfile
from unittest import TestCase

from ontology import OntologyConfigError, load_ontology


_check = TestCase()


def _node(node_id, *, name=None, aliases=(), description="Definition", parents=()):
    return (f"[{node_id}]\n"
            f"name = {json.dumps(name or node_id+' label', ensure_ascii=False)}\n"
            f"aliases = {json.dumps(aliases, ensure_ascii=False)}\n"
            f"description = {json.dumps(description)}\n"
            f"parents = {json.dumps(parents)}\n\n")


def _load(text):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "fixture.toml"
        p.write_text(text, encoding="utf-8")
        return load_ontology(p)


def _diamond():
    return [_node("root"), _node("other"), _node("left", parents=["root"]),
            _node("right", parents=["root"]),
            _node("leaf", name="Leaf name", aliases=["Leaf", "LE AF"], parents=["right", "left"])]


def test_queries_follow_canonical_direction_and_deduplicate():
    graph = _load("".join(_diamond()))
    assert graph.roots() == ("other", "root")
    assert graph.parents("leaf") == ("left", "right")
    assert graph.children("root") == ("left", "right")
    assert graph.children("other") == ()
    assert graph.ancestors("leaf") == ("left", "right", "root")
    assert graph.ancestors("root") == ()
    assert graph.descendants("root") == ("leaf", "left", "right")
    assert graph.descendants("leaf") == ()
    assert graph.expand(x for x in ["leaf", "right", "leaf", "other"]) == (
        "leaf", "left", "other", "right", "root"
    )
    assert graph.expand([]) == ()


def test_exact_resolution_and_invalid_queries():
    graph = _load("".join(_diamond()))
    assert graph.resolve("   ＬＥ    ＡＦ  ") == "leaf"
    assert graph.resolve("LEAF\u00a0name") == "leaf"
    assert graph.resolve("leaf") == "leaf"
    assert graph.resolve("lea") is None
    for call in (graph.get, graph.parents, graph.children, graph.ancestors, graph.descendants):
        with _check.assertRaises(KeyError):
            call("absent")
    with _check.assertRaises(KeyError):
        graph.expand(["leaf", "absent"])
    with _check.assertRaises(TypeError):
        graph.expand("leaf")
    with _check.assertRaises(ValueError):
        graph.resolve("　 ")


def test_rejects_toml_duplicates_and_bad_fields_types():
    for text, pattern in [
        ("", "at least one"),
        (_node("Bad_ID"), "invalid node ID"),
        (_node("first__last"), "invalid node ID"),
        (_node("one") * 2, "declare|overwrite"),
        (_node("one").replace("[one]", '["one.two"]'), "invalid node ID"),
        ('hello = "bad"', "expected a node table"),
        (_node("one") + "unexpected = 1", "unknown fields"),
        (_node("one").replace('description = "Definition"\n', ''), "missing fields"),
        (_node("one").replace('description = "Definition"', 'description = " "'), "nonblank"),
        (_node("one").replace("aliases = []", 'aliases = "one"'), "array of strings"),
        (_node("one").replace("parents = []", "parents = [2]"), r"parents\[0\]"),
    ]:
        with _check.assertRaisesRegex(OntologyConfigError, pattern):
            _load(text)


def test_rejects_invalid_edges_and_gives_cycle_path():
    for text, pattern in [
        (_node("a", parents=["missing"]), "unknown parent 'missing'"),
        (_node("a", parents=["a"]), "self-reference"),
        (_node("a") + _node("b", parents=["a", "a"]), "duplicate parent"),
        (_node("a", parents=["b"]) + _node("b", parents=["c"]) + _node("c", parents=["a"]),
         "a -> b -> c -> a"),
    ]:
        with _check.assertRaisesRegex(OntologyConfigError, pattern):
            _load(text)


def test_rejects_normalized_name_alias_and_id_collisions():
    for text in [
        _node("a", name="名称") + _node("b", aliases=["名称"]),
        _node("a", name="ＫＥＹ") + _node("key"),
        _node("a", aliases=["x  y"]) + _node("b", aliases=["Ｘ Ｙ"]),
        _node("a", aliases=[" HBM ", "ｈｂｍ"]),
    ]:
        with _check.assertRaisesRegex(OntologyConfigError, "conflict|duplicate normalized alias"):
            _load(text)


def test_snapshot_immutable_and_versioned_by_content_not_order():
    parts = _diamond()
    graph = _load("".join(parts))
    changed_order = list(reversed(parts))
    changed_order[0] = changed_order[0].replace('"right", "left"', '"left", "right"').replace(
        '"Leaf", "LE AF"', '"LE AF", "Leaf"'
    )
    assert _load("# comment\n" + "\n".join(changed_order)).version == graph.version
    assert len(graph.version) == 64
    for old, new in [("Definition", "Revised"), ("Leaf name", "New name"),
                     ("LE AF", "Alternate"), ('"right", "left"', '"right"')]:
        assert _load("".join(parts).replace(old, new)).version != graph.version
    with _check.assertRaises(FrozenInstanceError):
        setattr(graph, "version", "modified")
    n = graph.get("leaf")
    with _check.assertRaises(FrozenInstanceError):
        setattr(n, "parents", ())
    assert n.parents == ("left", "right") and graph.ancestors("leaf") == ("left", "right", "root")


def test_deep_dag_needs_no_recursion_and_module_has_only_stdlib_dependencies():
    graph = _load("".join(_node(f"node_{i}", parents=[f"node_{i-1}"] if i else [])
                          for i in range(1050)))
    assert len(graph.ancestors("node_1049")) == 1049
    assert len(graph.descendants("node_0")) == 1049
    from sys import stdlib_module_names

    root = Path(__file__).resolve().parents[2] / "ontology"
    for p in root.glob("*.py"):
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Import):
                assert all(a.name.split(".")[0] in stdlib_module_names for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.level == 0:
                assert n.module and n.module.split(".")[0] in stdlib_module_names


def test_official_graph_keeps_verified_links_and_distinct_meanings():
    graph = load_ontology()
    assert len(graph.roots()) == 7
    for child, parent in [
        ("hbm", "memory_chip"), ("memory_chip", "semiconductors"),
        ("compressed_air_energy_storage", "energy_storage"),
        ("solar_equipment", "power_equipment"), ("gold", "precious_metals"),
        ("real_interest_rate", "interest_rate"),
    ]:
        assert parent in graph.parents(child)
    assert graph.resolve("ＨＢＭ") == "hbm"
    for child, forbidden in [
        ("gold", "real_interest_rate"), ("gold", "industry"), ("gold_mining", "gold"),
        ("hbm", "ai_computing"), ("battery", "energy_storage"), ("solar_equipment", "solar_power"),
        ("macro_liquidity", "market_liquidity"), ("asset_allocation", "asset"),
        ("earnings_forecast", "profit"),
    ]:
        assert forbidden not in graph.ancestors(child)

def test_reviewed_dual_parents_do_not_reuse_ambiguous_industry_or_return_aliases():
    graph = load_ontology()
    assert graph.parents("advanced_packaging") == ("semiconductors", "technology")
    assert graph.parents("semiconductor_equipment") == ("machinery_equipment", "semiconductors")
    for root in ("machinery_equipment", "semiconductors"):
        assert "semiconductor_equipment" in graph.descendants(root)
    for root in ("semiconductors", "technology"):
        assert "advanced_packaging" in graph.descendants(root)
    assert graph.ancestors("semiconductor_equipment").count("industry") == 1
    assert graph.resolve("实际收益率") is None and graph.resolve("实际利率") == "real_interest_rate"
    assert "energy_storage" not in graph.ancestors("energy_storage_equipment")
    assert "ai_computing" not in graph.ancestors("liquid_cooling")
    assert "embodied_ai" not in graph.ancestors("humanoid_robot")
