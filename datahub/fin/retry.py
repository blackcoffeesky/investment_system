"""兼容旧模块。"""

import sys

from datahub.sources import retry as _implementation

sys.modules[__name__] = _implementation
