"""旧存储模块的兼容导入路径。"""

import sys

from datahub.core import write as _implementation

sys.modules[__name__] = _implementation
