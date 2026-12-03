"""旧导入路径转发。"""

import sys

from datahub.parsers import wgc_etf as _implementation

sys.modules[__name__] = _implementation
