"""使用部署数据检查 adapter 面板的新鲜度。"""

from __future__ import annotations

import argparse

import pandas as pd

from shared.adapter import Panel, get_data

FRESH_DAYS = 5


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--today", help="参考日期，缺省为本地当天")
    args = parser.parse_args(argv)
    today = pd.Timestamp(args.today).normalize() if args.today else pd.Timestamp.today().normalize()

    failed = False
    for panel in Panel:
        try:
            frame = get_data(panel)
            if frame.empty:
                raise ValueError("面板为空")
            last = frame.index[-1]
            lag = (today - last).days
            healthy = 0 <= lag <= FRESH_DAYS
            print(f"{panel.name} {'OK' if healthy else 'FAIL'} {last.date()} "
                  f"相差 {lag} 天（允许 0–{FRESH_DAYS} 天）")
            failed |= not healthy
        except (KeyError, ValueError, OSError) as exc:
            print(f"{panel.name} FAIL {exc}")
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
