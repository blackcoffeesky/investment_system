"""兼容旧模块。"""

import sys

from datahub.check import coverage as _implementation

sys.modules[__name__] = _implementation
