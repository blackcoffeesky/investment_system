"""兼容旧模块。"""

import sys

from datahub import derive as _implementation

sys.modules[__name__] = _implementation
