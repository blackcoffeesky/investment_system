"""兼容旧导入路径。"""

import sys

from datahub.imports import cli as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
