"""Keep handoff artifacts aligned with the shipped server and frozen evaluation."""

import json
from pathlib import Path

import pytest

from bench.evaluate import MODEL_DIGEST, cases, populate
from examples.subscribe import events
from manosaba_mcp.context import packet
from manosaba_mcp.store import Ledger
from manosaba_mcp.web import create_app

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads((ROOT / path).read_text(encoding="utf-8-sig"))


def test_public_spec(cfg):
    spec = read("docs/openapi.json")
    assert create_app(cfg).openapi() == spec
    assert len(spec["paths"]) == 13
    assert spec["security"] == [{"Bearer": []}]
    assert "/ui/guess" not in spec["paths"]
    assert cfg.token not in json.dumps(spec)
    ok = spec["paths"]["/v1/stream"]["get"]["responses"]["200"]
    assert "text/event-stream" in ok["content"]
    assert "Record" in spec["components"]["schemas"]


def test_subscriber_complete_events_only():
    example = ["id: 1:1", "event: record", 'data: {"seq":1}', ""]
    assert list(events([": ping", "", *example, *example[:-1]])) == [("1:1", {"seq": 1})]
    with pytest.raises(SystemExit, match="切换"):
        list(events(["event: reset", "data: {}", ""]))


def test_first_glyph_observations_keep_elapsed_times_and_usage_separate():
    report = read("bench/first_glyph_results.json")
    items = report["items"]
    for row in items:
        assert row["series"] in report["series"]
        t = row["elapsed_s"]
        assert t["onset"] == 0 <= t["full_line"] <= t["stable"] <= t["ocr"] <= t["send"]
        assert t["send"] <= t["first_delta"] <= t["first_chinese_delta"] <= t["complete"]
        assert t["complete"] <= t["accepted"] <= t["paint"] <= t["screen"] <= t["full"]
        u = row["tokens"]
        assert 0 <= u["cached_in_input"] <= u["input"]
        assert 0 <= u["reasoning_in_output"] <= u["output"]
        assert u["total"] == u["input"] + u["output"]
    for series in ("game_before", "game_after", "fixture"):
        samples = [r for r in items if r["series"] == series]
        models = {(r["model"], r["effort"]) for r in samples}
        assert models == {("gpt-6.3-astra", "medium"), ("gemini-4-neon-high", "high")}
        pairs = {(r["sample"], r["model"]) for r in samples}
        assert len(pairs) == len(samples) == (8 if series == "fixture" else 2)


def test_offline_companion_report_is_reproducible_without_a_model(monkeypatch):
    from bench.companion_replay import report

    # Check the actual counts when the vocabulary is cached. A clean checkout
    # still verifies every prompt and scheduling decision with no network access.
    def no_download(*args, **kwargs):
        raise FileNotFoundError

    try:
        import tiktoken
        import tiktoken.load

        with monkeypatch.context() as local:
            local.setattr(tiktoken.load, "read_file", no_download)
            enc = tiktoken.get_encoding("o200k_base")
    except (ImportError, FileNotFoundError):
        enc = None
    replay = report((lambda text: len(enc.encode_ordinary(text))) if enc is not None else len)
    saved = read("bench/companion_results.json")
    if enc is not None:
        assert replay == saved
    assert replay["seconds"] == saved["seconds"] == 3600
    assert replay["frames"] == saved["frames"] == 474
    assert len(replay["hour"]) == len(saved["hour"]) == 16
    assert replay["prompt_sha256"] == saved["prompt_sha256"]
    for row, expected in zip(replay["routing"], saved["routing"], strict=True):
        assert row["primary_calls"] + row["deep_calls"] == row["retained_focus_and_peer"]
        assert row["deep_calls"] == expected["deep_calls"] > 0
    for row in replay["coverage"] + replay["deep_coverage"]:
        assert not row["missing"] and row["all_evidence"] == row["questions"]
    for row, expected in zip(replay["hour"], saved["hour"], strict=True):
        assert row["primary_calls"] == row["retained_focus_and_peer"]
        assert row["expired"] == 0
        if row["seconds_per_reply"] <= 5:
            assert row["panel_only_if_spoken"] == 0
        if row["seconds_per_reply"] > 9:
            assert row["panel_only_if_spoken"] >= row["primary_calls"] - 1
        assert row["oldest_focus_s"] <= 0.65
        assert expected["payload_o200k"] > 0
        for key, value in row.items():
            if key != "payload_o200k":
                assert expected[key] == value
    for section in ("coverage", "deep_coverage"):
        for row, expected in zip(replay[section], saved[section], strict=True):
            assert expected["full_o200k"] > expected["selected_o200k"] > 0
            assert row["all_evidence"] == expected["all_evidence"] == row["questions"]
            assert row["missing"] == expected["missing"] == []


@pytest.mark.parametrize("holdout", [False, True])
def test_frozen_quality_report(tmp_path, holdout):
    report = read("bench/" + ("holdout_results.json" if holdout else "results.json"))
    summary, rows = report["summary"], report["items"]
    assert summary["sha256"] == MODEL_DIGEST
    assert summary["questions"] == len(rows) == 60
    assert summary["all_evidence"] == sum(not row["missing_evidence"] for row in rows)
    for name in ("full", "lean"):
        for key in ("_tokens", "_correct", "_o200k"):
            assert summary[name + key] == sum(row[name + key] for row in rows)
        for row in rows:
            assert row[name + "_correct"] == (row[name + "_answer"] == row["expected"])
    assert summary["lost"] == sum(row["full_correct"] and not row["lean_correct"] for row in rows)
    assert summary["gained"] == sum(row["lean_correct"] and not row["full_correct"] for row in rows)
    assert summary["lost"] * 10 < summary["full_correct"]
    assert summary["passed"] and summary["lean_tokens"] < summary["full_tokens"]
    # Rebuild every selected packet without downloading a model or a tokenizer.
    pos = 0
    for i, case in enumerate(cases(holdout)):
        db = Ledger(tmp_path / str(i) / "cases.db")
        refs = populate(db, case, i, holdout)
        for q, (gold, question, _) in enumerate(case["questions"], 1):
            ctx = packet(db, question)
            row = rows[pos]
            assert (case["name"], q, ctx["kept"]) == (row["case"], row["q"], row["kept"])
            assert row["missing_evidence"] == [ref for ref in gold if refs[ref] not in ctx["ids"]]
            pos += 1
    assert pos == len(rows)
