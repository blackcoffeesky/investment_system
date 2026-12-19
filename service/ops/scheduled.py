"""Same-host scheduler client: trigger the authenticated Web state-machine entry."""
from __future__ import annotations

import argparse
import os
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    # A successful POST hands off to the background worker; do not open /ops.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trigger() -> int:
    # No hostname, proxy environment or CLI credentials enter this request.
    from urllib.request import ProxyHandler

    req = Request("http://127.0.0.1:8000/task/run", data=b"mode=scheduled", method="POST",
                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    token = os.environ.get("SERVICE_TOKEN", "")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=10) as response:
            print(f"Quant scheduled trigger unexpected status: HTTP {response.status}")
    except HTTPError as exc:
        if exc.code == 303:
            print("Quant scheduled run accepted")
            return 0
        if exc.code == 409:
            print("Quant scheduled run skipped: active run or pending confirmation")
            return 0
        print(f"Quant scheduled trigger failed: HTTP {exc.code}")
    except OSError as exc:
        print(f"Quant scheduled trigger failed: {type(exc).__name__}")
    return 1


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    return trigger()


if __name__ == "__main__":
    raise SystemExit(main())
