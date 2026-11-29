"""静态引用检查：`store.<attr>` 必须真的存在于 `state_layer.store`。

**防的是什么**：删/改 `store` 的公开函数后，**没有任何调用方**的死代码不会在测试里被执行，
`import` 也不会报错——只会在真正被调用的那一刻 `AttributeError`。
（实例：`profile.load_labels` 引用已删的 `store.labels_any`，全仓零调用，所有测试全绿。）

只查 `store`（本轮实际踩的坑）；不扩展到"所有模块所有属性"——那会撞上一堆动态属性误报。
报错带 **文件:行号**。
"""

from __future__ import annotations

import ast
import pathlib

import state_layer.store as store_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = ROOT / "state_layer"


def _store_aliases(tree: ast.AST) -> set[str]:
    """找出本文件里指向 `state_layer.store` 模块的本地名字。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "state_layer":
            for a in node.names:
                if a.name == "store":
                    names.add(a.asname or a.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "state_layer.store":
            # from state_layer.store import X → 直接查 X 是否存在
            for a in node.names:
                if not hasattr(store_mod, a.name):
                    raise AssertionError(
                        f"{node.lineno}: from state_layer.store import {a.name} —— 该名称不存在")
    return names


def test_store_attributes_exist():
    bad: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        if "__pycache__" in str(py):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        aliases = _store_aliases(tree)
        if not aliases:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in aliases):
                if not hasattr(store_mod, node.attr):
                    bad.append(f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: "
                               f"{node.value.id}.{node.attr}")
    assert not bad, "引用了 state_layer.store 里不存在的属性：\n" + "\n".join(bad)
