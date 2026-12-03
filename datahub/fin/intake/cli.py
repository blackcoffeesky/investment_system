"""旧导入路径转发。"""

import sys

from datahub import intake as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
