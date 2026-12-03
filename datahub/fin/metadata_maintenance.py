"""旧存储模块的兼容导入路径。"""

import sys

from datahub.core import metadata_maintenance as _implementation

sys.modules[__name__] = _implementation
