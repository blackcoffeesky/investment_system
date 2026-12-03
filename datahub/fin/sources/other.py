"""兼容旧来源导入路径。"""

from datahub.sources.api.cftc import cot_gold_net
from datahub.sources.api.fred import fred, us_cpi_surprise
from datahub.sources.api.world_tension import world_tension
from datahub.sources.api.xaus import xaus_gold
from datahub.sources.csv_files import CSV_DECLARATIONS, manual_table

__all__ = ["CSV_DECLARATIONS", "cot_gold_net", "fred", "manual_table", "us_cpi_surprise",
           "world_tension", "xaus_gold"]
