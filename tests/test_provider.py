import json
from dataclasses import replace

import httpx
import pytest

from manosaba_mcp.models import Ask, Guess, Observation
from manosaba_mcp.provider import ask
from manosaba_mcp.store import Problem


@pytest.fixture
def setup(cfg, db, monkeypatch):
    conf = replace(cfg, service="unit", registry=cfg.home / "registry.json")
    api = {
        "baseUrl": "https://model.test/v1",
        "path": "/chat/completions",
        "model": "unit-model",
        "keyEnv": "UNIT_KEY",
        "backupKeyEnv": "UNIT_ALT",
        "protocol": "openai-chat-completions",
    }
    conf.registry.write_text(json.dumps({"apis": {"unit": api}}), encoding="utf-8")
    monkeypatch.setenv("UNIT_KEY", "placeholderA")
    monkeypatch.setenv("UNIT_ALT", "placeholderB")
    db.observe(Observation(text="楼上灯还亮着。", visible=True))
    db.seal(Guess(suspect="不能泄露的猜测", method="手法", motive="动机", confidence=80), "player")
    return conf, db, Ask(question="楼上情况？")


async def test_retry_only_on_401(setup):
    cfg, db, question = setup
    attempted = []

    def handle(request):
        attempted.append(request.headers["Authorization"])
        payload = json.loads(request.content)
        assert payload["model"] == "unit-model"
        assert str(request.url) == "https://model.test/v1/chat/completions"
        assert "不能泄露的猜测" not in str(payload)
        assert "楼上灯还亮着。" in str(payload)
        if len(attempted) == 1:
            return httpx.Response(401, json={"detail": "do not show upstream"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "灯亮着 #1"}}],
                "usage": {"prompt_tokens": 68, "completion_tokens": 7},
            },
        )

    result = await ask(cfg, db, question, transport=httpx.MockTransport(handle))
    assert result["input_tokens"] == 68 and result["cited"] == [1]
    assert attempted == ["Bearer placeholderA", "Bearer placeholderB"]


@pytest.mark.parametrize("code", [400, 403, 429, 500, 503])
async def test_no_retry_for_other_http_failures(setup, code):
    cfg, db, question = setup
    calls = []

    def handle(request):
        calls.append(1)
        return httpx.Response(code, json={"detail": "confidential-provider-data"})

    with pytest.raises(Problem) as e:
        await ask(cfg, db, question, transport=httpx.MockTransport(handle))
    assert len(calls) == 1 and "confidential" not in str(e.value)


async def test_header_protocol_and_missing_primary(setup, monkeypatch):
    cfg, db, question = setup
    info = json.loads(cfg.registry.read_text(encoding="utf-8"))
    info["apis"]["unit"].update(
        protocol="google-generate-content", path="/{model}:generateContent", apiKeyHeader="x-test"
    )
    cfg.registry.write_text(json.dumps(info), encoding="utf-8")
    monkeypatch.delenv("UNIT_KEY")

    def handle(request):
        assert request.headers["x-test"] == "placeholderB"
        assert "Authorization" not in request.headers
        assert request.url.path == "/v1/unit-model:generateContent"
        assert "contents" in json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"thought": True, "text": "internal"}, {"text": "#1 有灯光"}]
                        }
                    }
                ]
            },
        )

    result = await ask(cfg, db, question, transport=httpx.MockTransport(handle))
    assert result["answer"] == "#1 有灯光"
    monkeypatch.delenv("UNIT_ALT")
    with pytest.raises(Problem, match="UNIT_KEY 或 UNIT_ALT"):
        await ask(cfg, db, question, transport=httpx.MockTransport(handle))


@pytest.mark.parametrize("unsupported", ["无从判断。", "猜测见 #22", "引用 #1 和 #22"])
async def test_bad_citation_blocked(setup, unsupported):
    cfg, db, question = setup
    handler = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"choices": [{"message": {"content": unsupported}}]})
    )
    with pytest.raises(Problem, match="拦下"):
        await ask(cfg, db, question, transport=handler)
