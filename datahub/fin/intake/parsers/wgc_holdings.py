"""兼容旧导入路径。"""

import sys

from datahub.parsers import wgc_holdings as _implementation

sys.modules[__name__] = _implementation
