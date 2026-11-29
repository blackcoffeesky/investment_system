"""扫白名单模块的公开属性引用，防止删函数后死代码仍在引用。

范围：`store` / `port` / `state_assets.base`（人审过的白名单，不自动扩展）。
覆盖的导入形式：
- `from state_layer import store`（别名也算）
- `from state_layer.store import X`（直接校验符号存在）
- `import state_layer.store as store`
- `from state_layer.state_assets import base`（模块经包导入）

报错带 **文件:行号: <模块>.<attr>**。
"""

from __future__ import annotations

import ast
import importlib
import pathlib

#: 只查这些"公开函数集合"模块；新增模块走 PR 讨论，不自动纳入。
WATCH = {
    "state_layer.store": "store",
    "state_layer.port": "port",
    "state_layer.state_assets.base": "base",
}
MODULES = {name: importlib.import_module(name) for name in WATCH}

ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = ROOT / "state_layer"


def _bad_refs(py: pathlib.Path) -> list[str]:
    """返回该文件里对白名单模块不存在属性的引用（`文件:行号: 模块.attr`）。"""
    tree = ast.parse(py.read_text(encoding="utf-8"))
    aliases: dict[str, str] = {}
    bad: list[str] = []

    def where(node) -> str:
        return f"{py.relative_to(ROOT).as_posix()}:{node.lineno}"

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in WATCH:                      # from <白名单模块> import X
                for a in node.names:
                    if not hasattr(MODULES[mod], a.name):
                        bad.append(f"{where(node)}: {WATCH[mod]}.{a.name}")
                    aliases[a.asname or a.name] = mod
            elif mod == "state_layer":            # from state_layer import store
                for a in node.names:
                    full = f"state_layer.{a.name}"
                    if full in WATCH:
                        aliases[a.asname or a.name] = full
            elif mod in ("state_layer.state_assets",):  # from <包> import base
                for a in node.names:
                    full = f"{mod}.{a.name}"
                    if full in WATCH:
                        aliases[a.asname or a.name] = full
        elif isinstance(node, ast.Import):        # import state_layer.store as store
            for a in node.names:
                if a.name in WATCH:
                    aliases[a.asname or a.name.split(".")[-1]] = a.name

    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases):
            mod = aliases[node.value.id]
            if not hasattr(MODULES[mod], node.attr):
                bad.append(f"{where(node)}: {WATCH[mod]}.{node.attr}")
    return bad


def test_watched_attributes_exist():
    bad: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        if "__pycache__" in str(py):
            continue
        bad.extend(_bad_refs(py))
    assert not bad, "引用了白名单模块里不存在的属性：\n" + "\n".join(bad)


# ---------------- 反例：两种导入形式都要能被抓到 ----------------
def _probe(src: str) -> str:
    tmp = PKG / "_probe_tmp.py"
    tmp.write_text(src, encoding="utf-8")
    try:
        return "\n".join(_bad_refs(tmp))
    finally:
        tmp.unlink(missing_ok=True)


def test_detects_alias_import():
    msg = _probe("import state_layer.store as st\n\n\ndef f():\n    return st.no_such_fn()\n")
    assert "_probe_tmp.py:5: store.no_such_fn" in msg, msg


def test_detects_package_module_import():
    msg = _probe("from state_layer.state_assets import base as b\n\n\n"
                 "def f():\n    return b.no_such_attr\n")
    assert "_probe_tmp.py:5: base.no_such_attr" in msg, msg
