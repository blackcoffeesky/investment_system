"""兼容旧模块。"""

import sys

from datahub.check import acknowledgements as _implementation

sys.modules[__name__] = _implementation
