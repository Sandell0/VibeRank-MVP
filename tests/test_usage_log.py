"""Every completed call leaves one usage line with tokens and the charge."""

import io
import json

from viberank import clients
from viberank.clients import ChatClient, usage_log_path


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _reply(monkeypatch, payload):
    monkeypatch.setattr(
        clients.urllib.request,
        "urlopen",
        lambda request, timeout=None: _Response(json.dumps(payload).encode()),
    )


PAYLOAD = {
    "id": "gen-1",
    "model": "lab/model-served",
    "choices": [{"message": {"content": "FINAL: 42"}, "finish_reason": "stop"}],
    "usage": {
        "prompt_tokens": 12,
        "completion_tokens": 30,
        "total_tokens": 42,
        "cost": 0.00125,
        "completion_tokens_details": {"reasoning_tokens": 21},
        "cost_details": {"upstream_inference_cost": 0.0009},
    },
}
MESSAGES = [
    {"role": "system", "content": "Answer exactly."},
    {"role": "user", "content": "What is six times seven?"},
]


def _client():
    return ChatClient("https://example.invalid/v1", "key", "lab/model", "OpenRouter")


def test_a_completed_call_is_logged_with_tokens_and_cost(monkeypatch, tmp_path):
    monkeypatch.setenv(clients.USAGE_LOG_ENV, str(tmp_path))
    _reply(monkeypatch, PAYLOAD)
    result = _client().complete_with_usage(MESSAGES, max_tokens=500)

    assert (result.cost_usd, result.reasoning_tokens, result.generation_id) == (0.00125, 21, "gen-1")
    (line,) = [json.loads(x) for x in usage_log_path().read_text().splitlines()]
    assert line["model"] == "lab/model" and line["served_model"] == "lab/model-served"
    assert (line["prompt_tokens"], line["completion_tokens"], line["reasoning_tokens"]) == (12, 30, 21)
    assert line["cost_usd"] == 0.00125 and line["upstream_cost_usd"] == 0.0009
    assert line["prompt_sha256"] == clients._sha256("What is six times seven?")
    assert line["max_tokens"] == 500 and line["generation_id"] == "gen-1"
    assert "six times seven" not in usage_log_path().read_text()


def test_each_call_appends_one_line(monkeypatch, tmp_path):
    monkeypatch.setenv(clients.USAGE_LOG_ENV, str(tmp_path))
    _reply(monkeypatch, PAYLOAD)
    for _ in range(3):
        _client().complete(MESSAGES)
    assert len(usage_log_path().read_text().splitlines()) == 3


def test_off_disables_the_log(monkeypatch, tmp_path):
    monkeypatch.setenv(clients.USAGE_LOG_ENV, "off")
    _reply(monkeypatch, PAYLOAD)
    assert usage_log_path() is None
    assert _client().complete(MESSAGES) == "FINAL: 42"


def test_a_reply_without_usage_is_still_logged(monkeypatch, tmp_path):
    monkeypatch.setenv(clients.USAGE_LOG_ENV, str(tmp_path))
    _reply(monkeypatch, {"choices": [{"message": {"content": "ok"}}]})
    result = _client().complete_with_usage(MESSAGES)
    assert result.cost_usd is None
    (line,) = [json.loads(x) for x in usage_log_path().read_text().splitlines()]
    assert line["cost_usd"] is None and line["prompt_tokens"] is None


def test_an_unwritable_log_does_not_fail_the_call(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    monkeypatch.setenv(clients.USAGE_LOG_ENV, str(blocker / "below"))
    _reply(monkeypatch, PAYLOAD)
    assert _client().complete(MESSAGES) == "FINAL: 42"
