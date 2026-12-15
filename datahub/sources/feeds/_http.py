"""外部 JSON API 的 HTTP 请求与错误处理。"""

from __future__ import annotations

_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _get(url: str, *, params: dict | None = None, timeout: int = 30,
         retries: int = 1) -> "requests.Response":
    """带浏览器 UA 的 GET：**非 200 必须响**，超时重试一次（间隔 3 秒）。

    为什么单独一个函数：`world_tension` 原先写的是

        if r.status_code == 200: ...   # 否则什么都不做

    → 403 被吞掉，最后只抛一句"没有返回任何数据"，**看不出是 403 还是真空**。
    这和 `INSERT OR REPLACE` 清空列、`fillna(0)` 伪造下跌是**同一类**：
    **该响的地方没响**。
    """
    import time

    import requests

    for attempt in range(retries + 1):
        try:
            r = requests.get(url, params=params, timeout=timeout,
                             headers={"User-Agent": _BROWSER_UA})
        except requests.exceptions.Timeout:
            if attempt < retries:
                time.sleep(3)
                continue
            raise RuntimeError(f"GET {url} 超时 {timeout}s（重试 {retries} 次后仍失败）")
        if r.status_code != 200:
            raise RuntimeError(f"GET {url} → HTTP {r.status_code}：{r.text[:120]!r}")
        return r
    raise RuntimeError(f"GET {url} 不应到这里")
