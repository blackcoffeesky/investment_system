"""日更使用的本地单值 CSV 来源。"""

from pathlib import Path

import pandas as pd

from datahub.registration import Schedule, scheduled
from datahub.sources.base import _clip

CLEAN_DIR = Path(__file__).resolve().parent / "manual"

def manual_table(start: str, end: str, table: str = "", **_) -> pd.Series:
    """手工维护的表：`datahub/sources/manual/<table>.csv`，列固定 `date,value`。

    文件名 = 表名；行缺失 = 该期未更新（交给 check 判断）；`#` 开头是注释。
    """
    p = CLEAN_DIR / f"{table}.csv"
    if not p.exists():
        raise FileNotFoundError(f"没有手工文件：{p}")
    d = pd.read_csv(p, encoding="utf-8-sig", comment="#")
    if d.empty:
        return pd.Series(dtype=float)
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d = d.dropna(subset=["date"]).set_index("date").sort_index()
    col = "value" if "value" in d.columns else d.columns[0]
    return _clip(pd.to_numeric(d[col], errors="coerce"), start, end)


CSV_DECLARATIONS = (
    scheduled("equity_fin_monthly", ("equity_fin_monthly",), manual_table,
              Schedule("series", note="人行社融表解析后导出"), method="file"),
    scheduled("insider_net", ("insider_net",), manual_table,
              Schedule("series", note="内部人净增持"), method="file"),
)
