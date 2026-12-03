"""部署面板健康检查保留五个自然日的门槛。"""

from unittest.mock import patch

import pandas as pd

from service import panel_health


def test_panel_health_uses_the_five_day_limit():
    frame = pd.DataFrame({"close": [1.0]}, index=pd.to_datetime(["2024-06-03"]))
    with patch.object(panel_health, "get_data", return_value=frame):
        assert panel_health.main(["--today", "2024-06-08"]) == 0
        assert panel_health.main(["--today", "2024-06-09"]) == 1
        assert panel_health.main(["--today", "2024-06-02"]) == 1
