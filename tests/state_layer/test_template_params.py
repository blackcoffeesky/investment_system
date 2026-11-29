"""模板参数双向断言：模板用到的变量必须都传了，传的变量都必须被用。

2026-11-29：`/state` 里曾同时传着 7 个模板 0 处引用的参数（`profile`/`avail`/`groups`/
`excluded`/`days`/`lo`/`hi`），其中 `profile` 每次页面加载都白算一遍画像。
人工看一遍不可靠，所以把这件事写成断言——以后再有死参数，测试直接红。

范围：只查本模块的 `diagnose.html`（`base.html` 在 service，不归这里）。
"""

from __future__ import annotations

import pathlib

import jinja2
from fastapi.testclient import TestClient

import state_layer.web.routes as R
from service.app import app

TPL = pathlib.Path(R.__file__).resolve().parent / "templates" / "diagnose.html"

#: Jinja 内置 / 循环里自带的，不算需要传的变量
BUILTIN = {"loop", "range", "dict", "lipsum", "cycler", "joiner", "namespace"}


def _template_vars() -> set[str]:
    """模板里作为**外部输入**读取的变量（排除 for 循环自己绑定的名字）。"""
    tree = jinja2.Environment().parse(TPL.read_text(encoding="utf-8"))

    bound: set[str] = set()
    for node in tree.find_all(jinja2.nodes.For):
        bound.update(n.name for n in node.target.find_all(jinja2.nodes.Name))
        if isinstance(node.target, jinja2.nodes.Name):
            bound.add(node.target.name)
    for node in tree.find_all(jinja2.nodes.Macro):
        bound.add(node.name)

    used = {n.name for n in tree.find_all(jinja2.nodes.Name) if n.ctx == "load"}
    return used - bound - BUILTIN


def _sent_keys() -> set[str]:
    """实际传给模板的上下文 key（拦一次渲染，记录参数）。"""
    captured: dict = {}
    real = R._tpl

    class _Fake:
        def TemplateResponse(self, request, name, context, *a, **kw):
            captured.update(context)
            from fastapi.responses import HTMLResponse

            return HTMLResponse("")

    R._tpl = lambda request: _Fake()
    try:
        TestClient(app).get("/state?asset=ashare")
    finally:
        R._tpl = real
    return set(captured)


def test_template_vars_all_supplied():
    used, sent = _template_vars(), _sent_keys()
    assert used <= sent, f"模板用了但没传：{sorted(used - sent)}"


def test_no_unused_template_params():
    used, sent = _template_vars(), _sent_keys()
    assert sent <= used, f"传了但模板没用（死参数）：{sorted(sent - used)}"
