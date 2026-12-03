"""兼容原命令：python -m datahub.fin.update。"""

from datahub.update import backfill, main, run

__all__ = ["run", "backfill"]


if __name__ == "__main__":
    raise SystemExit(main())
