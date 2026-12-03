"""兼容旧导入路径。"""

import sys

from datahub.sources import guard as _implementation

sys.modules[__name__] = _implementation
