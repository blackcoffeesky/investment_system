"""兼容原文件导入命令。"""

from datahub import intake as cli

if __name__ == "__main__":
    raise SystemExit(cli.main())
