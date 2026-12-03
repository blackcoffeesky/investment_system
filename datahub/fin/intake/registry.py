"""旧文件入口清单从统一注册投影。"""

from datahub.registration import hint_for, load_registry

_registry = load_registry()
SOURCES = _registry.file_sources()
TABLE_TO_KEY = {table: key for key, source in SOURCES.items()
                for table in _registry.datasets[source.dataset].tables}
