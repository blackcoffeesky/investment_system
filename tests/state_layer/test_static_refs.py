"""静态引用检查：白名单模块的 `<模块>.<attr>` 必须真的存在。

**防的是什么**：删/改 `store` 的公开函数后，**没有任何调用方**的死代码不会在测试里被执行，
`import` 也不会报错——只会在真正被调用的那一刻 `AttributeError`。
（实例：`profile.load_labels` 引用已删的 `store.labels_any`，全仓零调用，所有测试全绿。）

只查**固定白名单**里的"公开函数集合"模块（见下面的 `WATCH`）。
不做开放式扫描：那会撞上一堆动态属性误报；白名单每一项都人审过，
**加白名单本身就是一个决策点**（新增模块走 PR 讨论，不自动纳入）。
报错带 **文件:行号: <模块>.<attr>**。
"""

from __future__ import annotations

import ast
import pathlib

import importlib

#: 只查这些"公开函数集合"模块；新增模块走 PR 讨论，不自动纳入。
WATCH = {
    "state_layer.store": "store",
    "state_layer.port": "port",
    "state_layer.state_assets.base": "base",
}

ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = ROOT / "state_layer"
MODULES = {name: importlib.import_module(name) for name in WATCH}


def _aliases(tree: ast.AST) -> dict[str, str]:
    """本文件里指向白名单模块的本地名字 → 模块全名。"""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module in WATCH:
            for a in node.names:
                if not hasattr(MODULES[node.module], a.name):
                    raise AssertionError(
                        f"{node.lineno}: from {node.module} import {a.name} —— 该名称不存在")
        elif node.module == "state_layer":
            for a in node.names:
                full = f"state_layer.{a.name}"
                if full in WATCH:
                    out[a.asname or a.name] = full
    return out


def test_watched_attributes_exist():
    bad: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        if "__pycache__" in str(py):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        aliases = _aliases(tree)
        if not aliases:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in aliases):
                mod = aliases[node.value.id]
                if not hasattr(MODULES[mod], node.attr):
                    bad.append(f"{py.relative_to(ROOT).as_posix()}:{node.lineno}: "
                               f"{WATCH[mod]}.{node.attr}")
    assert not bad, "引用了白名单模块里不存在的属性：\n" + "\n".join(bad)
