"""兼容旧导入路径。"""

import sys

from datahub.imports import single as _implementation

sys.modules[__name__] = _implementation
