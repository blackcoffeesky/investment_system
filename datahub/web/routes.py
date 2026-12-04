"""数据层页面：表清单 + 手工数据录入。

原则：**日常维护不该碰命令行**。
- 看：所有表的频率、来源、起止、是否过期
- 改：手工源上传文件，或直接录一个 (日期, 数值)
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from datahub import registration
from datahub.intake import RAW_DIR

from service.registry import Module, register

router = APIRouter()

TEMPLATES = Path(__file__).parent / "templates"
MAX_UPLOAD_MB = 20


def _tpl(request: Request):
    return request.app.state.templates


def _db_ready() -> bool:
    try:
        from datahub.core.read import tables

        return len(tables()) > 0
    except Exception:  # noqa: BLE001
        return False


@router.get("/data", response_class=HTMLResponse)
def index(request: Request, only: str = "manual"):
    if not _db_ready():
        return _tpl(request).TemplateResponse(
            request, "data_empty.html", {"max_mb": MAX_UPLOAD_MB})

    from datahub.core.read import metadata

    meta = metadata()
    registry = registration.load_registry()
    multi_sources: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for source in registry.sources.values():
        targets = registry.datasets[source.dataset].tables
        if len(targets) > 1:
            for table in targets:
                multi_sources.setdefault(table, []).append((source.id, targets))
    rows = []
    for _, r in meta.iterrows():
        name = str(r["name"])
        rows.append({
            "name": name,
            "freq": str(r.get("freq") or ""),
            "market": str(r.get("market") or ""),
            "kind": str(r.get("kind") or "single"),
            "start": str(r.get("start_date") or ""),
            "end": str(r.get("end_date") or ""),
            "note": str(r.get("note") or ""),
            "multi_sources": multi_sources.get(name, []),
        })
    if only == "manual":
        keep = {"cb_holdings", "gold_etf_holdings", "insider_net",
                "equity_fin_monthly"}
        rows = [r for r in rows if r["name"] in keep]

    return _tpl(request).TemplateResponse(
        request, "data_index.html",
        {"rows": rows, "only": only, "sources": registry.file_labels(),
         "max_mb": MAX_UPLOAD_MB})


@router.post("/data/upload")
async def upload(request: Request, source: str | None = Form(None),
                 dataset: str | None = Form(None),
                 file: UploadFile = File(...), load: str = Form("1"),
                 kind: str = Form("raw")):
    registry = registration.load_registry()
    key = dataset or source or ""
    selected = registry.intake_dataset(key)
    if selected is None:
        raise HTTPException(400, f"未知数据集：{key}")

    raw = (file.filename or "upload.xlsx").replace("\\", "_").replace("/", "_")
    formats = {"csv"} if kind == "standard" else {
        fmt for parser in registry.parsers.values() if parser.dataset == selected.id for fmt in parser.formats
    }
    if kind not in selected.inputs or Path(raw).suffix.lower().lstrip(".") not in formats:
        raise HTTPException(400, "所选数据集不支持此输入格式")

    blob = await file.read()
    if len(blob) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_MB} MB")

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    target = RAW_DIR / raw
    target.write_bytes(blob)

    from datahub.intake import run_report

    code, written, parsed, changes = run_report(key, str(target), load=load == "1", kind=kind,
                                  origin="manual_upload", registry=registry)
    if code:
        raise HTTPException(400, f"入库失败（退出码 {code}），到服务器日志看原因")

    if load != "1" and changes is not None:
        records = changes.assign(date=changes["date"].dt.strftime("%Y-%m-%d")).to_dict("records")
        return {"dataset": selected.id, "parsed": parsed, "written": written, "changes": records}

    return RedirectResponse("/data?only=manual", status_code=303,
                            headers={"X-DataHub-Written": str(written)})


@router.post("/data/manual")
async def manual(request: Request, table: str = Form(...),
                 date: str = Form(...), value: str = Form(...),
                 confirm: str = Form("")):
    from datahub.core import write

    if not table or not date:
        raise HTTPException(400, "表和日期都要填")
    try:
        res = write.upsert_single(table, date, value, overwrite=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"写入失败：{type(e).__name__}: {e}") from e

    return _tpl(request).TemplateResponse(
        request, "data_index.html",
        {"rows": [], "only": "manual", "sources": registration.load_registry().file_labels(),
         "max_mb": MAX_UPLOAD_MB, "result": res})


def register_module() -> Module:
    from datahub.port import get_port

    return register(Module(
        name="datahub", label="数据", router=router,
        template_dir=Path(__file__).parent / "templates",
        nav=[("数据", "/data")],
        service_port_factory=get_port))
