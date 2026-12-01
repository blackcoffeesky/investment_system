"""从命令行扫描数据完整性或登记已知缺口。"""

import argparse
import sys

from datahub.fin.check.acknowledgements import ack
from datahub.fin.check.integrity import run


def main() -> None:
    # Python 3.14 起 argparse 能从 -m 保留模块名；较早版本保留检查命令的历史名称。
    prog = "check.py" if sys.version_info < (3, 14) else None
    ap = argparse.ArgumentParser(prog=prog)
    ap.add_argument("--ack", help="登记已知缺口：表名:日期[,日期…]")
    ap.add_argument("--reason", default="")
    a = ap.parse_args()
    if a.ack:
        name, _, dates = a.ack.partition(":")
        n = ack(name.strip(), [d.strip() for d in dates.split(",") if d.strip()], a.reason)
        print(f"已登记 {n} 条")
    df = run()
    print(f"\n问题表数 {len(df)}")
    print(df.to_string(index=False) if len(df) else "全部通过")


if __name__ == "__main__":
    main()
