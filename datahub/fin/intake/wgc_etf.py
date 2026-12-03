"""兼容旧导入路径。"""

import sys

from datahub.imports import wgc_etf as _implementation

sys.modules[__name__] = _implementation
