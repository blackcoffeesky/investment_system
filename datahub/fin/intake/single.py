"""旧导入路径转发。"""

import sys

from datahub.core import write as _implementation

sys.modules[__name__] = _implementation
