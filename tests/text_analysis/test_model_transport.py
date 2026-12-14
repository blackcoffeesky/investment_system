from io import BytesIO
import json
import urllib.error
from unittest.mock import patch

from text_analysis.analysis.reading import SYSTEM, reading_client, request_suffix


def test_model_wire_and_bounded_retry_remain_legacy_compatible():
    payload = {"model": "deepseek-flash", "choices": [
        {"finish_reason": "stop", "message": {"content": "{\"ok\":true}"}},
    ], "usage": {"prompt_tokens": 40, "completion_tokens": 7}}
    sent, calls = [], []
    def provider(req, *, timeout):
        assert timeout == 90
        sent.append(json.loads(req.data))
        if len(sent) == 1:
            raise urllib.error.URLError("fixture transient")
        return BytesIO(json.dumps(payload).encode())
    with patch.dict("os.environ", {"DeepSeek_API_KEY": "offline-fixture"}):
        with patch("text_analysis.analysis.model.urllib.request.urlopen", side_effect=provider):
            with patch("text_analysis.analysis.model.time.sleep"):
                assert reading_client(calls.append)(
                    "summary", {"bibliography": {}}, {"T001": {"text": "依据", "sha256": "x"}},
                    {}, "固定提示", 4000,
                ) == {"ok": True}
    assert len(sent) == len(calls) == 2 and sent[0] == sent[1]
    message = sent[0]["messages"]
    assert message[0] == {"role": "system", "content": SYSTEM}
    assert message[1]["content"][0]["text"].endswith(request_suffix("summary"))
    assert '"sha256"' not in message[1]["content"][0]["text"]
    assert sent[0]["temperature"] == 0 and sent[0]["thinking"] == {"type": "disabled"}
    assert calls[0]["error"] == "URLError" and calls[1]["usage"] == payload["usage"]
