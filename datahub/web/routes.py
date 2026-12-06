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
from datahub.intake import RAW_DIR, IntakeError, submit, submit_file
import pandas as pd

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


def _single_entry_options(registry: registration.Registry) -> dict[str, str]:
    labels = registry.file_labels()
    return {dataset.tables[0]: labels[key] for key, dataset in registry.intake_datasets().items()
            if len(dataset.tables) == 1 and "csv" in registry.intake_formats(dataset, "standard")}


@router.get("/data", response_class=HTMLResponse)
def index(request: Request, only: str = "manual"):
    if not _db_ready():
        return _tpl(request).TemplateResponse(
            request, "data_empty.html", {"max_mb": MAX_UPLOAD_MB})

    from datahub.core.read import metadata

    meta = metadata()
    registry = registration.load_registry()
    multi_sources: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for source, dataset, _ in registry.scheduled_sources(financial_only=True):
        targets = dataset.tables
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
        keep = registry.manual_tables()
        rows = [r for r in rows if r["name"] in keep]

    return _tpl(request).TemplateResponse(
        request, "data_index.html",
        {"rows": rows, "only": only, "sources": registry.file_labels(),
         "max_mb": MAX_UPLOAD_MB, "single_entry_options": _single_entry_options(registry)})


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
    formats = registry.intake_formats(selected, kind)
    if Path(raw).suffix.lower().lstrip(".") not in formats:
        raise HTTPException(400, "所选数据集不支持此输入格式")

    blob = await file.read()
    if len(blob) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {MAX_UPLOAD_MB} MB")

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    target = RAW_DIR / raw
    target.write_bytes(blob)

    try:
        result = submit_file(key, target, load=load == "1", kind=kind, registry=registry)
    except IntakeError as exc:
        raise HTTPException(400, f"导入失败（{exc.stage}）：{exc}") from exc

    if load != "1":
        changes = result.flat_changes()
        records = changes.assign(date=changes["date"].dt.strftime("%Y-%m-%d")).to_dict("records")
        return {"dataset": selected.id, "parsed": result.parsed_rows, "written": result.written_rows,
                "changes": records}

    return RedirectResponse("/data?only=manual", status_code=303,
                            headers={"X-DataHub-Written": str(result.written_rows)})


@router.post("/data/manual")
async def manual(request: Request, table: str = Form(...),
                 date: str = Form(...), value: str = Form(...)):
    registry = registration.load_registry()
    if table not in _single_entry_options(registry):
        raise HTTPException(400, "该表未开放单行补录")
    dataset = next(item for item in registry.intake_datasets().values() if item.tables == (table,))
    try:
        result = submit(dataset.id, registration.BUSINESS_TARGET, kind="standard",
                        content=pd.DataFrame({"date": [date], "value": [value]}),
                        mode="commit", registry=registry)
    except IntakeError as exc:
        raise HTTPException(400, f"导入失败（{exc.stage}）：{exc}") from exc
    return _tpl(request).TemplateResponse(
        request, "data_index.html",
        {"rows": [], "only": "manual", "sources": registry.file_labels(),
         "single_entry_options": _single_entry_options(registry), "max_mb": MAX_UPLOAD_MB,
         "result": {"table": table, "date": date, "written": result.written_rows}})


def register_module() -> Module:
    from datahub.port import get_port

    return register(Module(
        name="datahub", label="数据", router=router,
        template_dir=Path(__file__).parent / "templates",
        nav=[("数据", "/data")],
        service_port_factory=get_port))
