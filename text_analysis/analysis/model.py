"""DeepSeek JSON transport, usage, budget and bounded retries."""

import base64
import json
import os
import time
import urllib.error
import urllib.request

MODEL = "deepseek-flash"
THINKING = "disabled"
TEMPERATURE = 0

class TransportError(ValueError):
    pass


class BudgetError(ValueError):
    pass


class JSONError(ValueError):
    def __init__(self, message, raw):
        super().__init__(message)
        self.raw = raw


def charge(usage):
    total = int(usage.get("prompt_tokens", 0))
    hit = int(usage.get("prompt_cache_hit_tokens", 0))
    return (
        hit * 0.006
        + (total - hit) * 0.30
        + int(usage.get("completion_tokens", 0)) * 1.2
    ) / 1e6


class DeepSeek:
    def __init__(self, log, *, system: str, suffix, project_ref, spent=0.0, budget=5.0, reserve=None):
        self.system = system
        self.suffix = suffix
        self.project_ref = project_ref
        self.log = log
        self.spent = spent
        self.budget = budget
        self.reserve = reserve

    def __call__(self, purpose, material, refs, assets, prompt, max_tokens):
        key = os.environ.get("DeepSeek_API_KEY")
        if not key:
            raise TransportError("DeepSeek_API_KEY is required")
        content = [
            {
                "type": "text",
                "text": prompt
                + "\n资料 JSON\n"
                + json.dumps(
                    {
                        "material": material,
                        "allowed_references": list(refs),
                        "available_image_ids": list(assets),
                        "references": {k: self.project_ref(v) for k, v in refs.items()},
                    },
                    ensure_ascii=False,
                )
                + self.suffix(purpose)
            }
        ]
        for ref, png in assets.items():
            content.extend(
                [
                    {"type": "text", "text": ref},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,"
                            + base64.b64encode(png).decode(),
                            "detail": "original",
                        },
                    },
                ]
            )
        request = urllib.request.Request(
            "https://api.deepseek.com/chat/completions",
            data=json.dumps(
                {
                    "model": MODEL,
                    "thinking": {"type": THINKING},
                    "temperature": TEMPERATURE,
                    "max_tokens": max_tokens,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": self.system},
                        {"role": "user", "content": content},
                    ],
                },
                ensure_ascii=False,
            ).encode(),
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
            },
        )
        # UTF-8 bytes + documented image ceiling bound the requested workload conservatively.
        cap = (
            (len(content[0]["text"].encode()) + len(self.system.encode()) + 512) * 0.30
            + len(assets) * 1024 * 0.30
            + max_tokens * 1.2
        ) / 1e6
        for attempt in range(2):
            if self.spent + cap > self.budget:
                raise BudgetError("evaluation budget reached")
            reservation = self.reserve(cap) if self.reserve else None
            start = time.perf_counter()
            try:
                with urllib.request.urlopen(request, timeout=90) as response:
                    data = json.load(response)
                choice = data["choices"][0]
                usage = data.get("usage", {})
                cost = charge(usage) if usage else cap
                self.spent += cost
                self.log(
                    dict(
                        purpose=purpose,
                        reservation=reservation,
                        attempt=attempt + 1,
                        refs=list(refs),
                        images=list(assets),
                        finish=choice["finish_reason"],
                        usage=usage,
                        usd_peak=cost,
                        seconds=time.perf_counter() - start,
                        model=data.get("model", MODEL),
                        response=choice["message"]["content"],
                    )
                )
                if choice["finish_reason"] != "stop":
                    raise JSONError("incomplete model output", choice["message"]["content"])
                try:
                    return json.loads(choice["message"]["content"])
                except (ValueError, TypeError) as exc:
                    raise JSONError("invalid JSON object", choice["message"]["content"]) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                status = getattr(exc, "code", None)
                self.spent += cap
                self.log(
                    dict(
                        purpose=purpose,
                        reservation=reservation,
                        attempt=attempt + 1,
                        refs=list(refs),
                        images=list(assets),
                        error=status or type(exc).__name__,
                        reserved_usd=cap,
                        seconds=time.perf_counter() - start,
                    )
                )
                if attempt or status not in {None, 429, 500, 502, 503, 504}:
                    raise TransportError(
                        f"API transport failure {status or type(exc).__name__}"
                    ) from None
                time.sleep(2)
