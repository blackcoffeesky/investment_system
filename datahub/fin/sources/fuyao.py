"""兼容旧来源模块导入路径。"""

import sys

from datahub.sources.api import fuyao as _implementation

sys.modules[__name__] = _implementation
