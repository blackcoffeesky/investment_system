"""兼容旧导入路径。"""

import sys

from datahub.imports import catalog as _implementation

sys.modules[__name__] = _implementation
