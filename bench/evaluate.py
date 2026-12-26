"""Paired local evaluation. The model sees records and shuffled options only."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import tempfile
import time
from pathlib import Path

from manosaba_mcp.context import RULES, line, packet, render_sync
from manosaba_mcp.models import Correction, Observation
from manosaba_mcp.store import Ledger

ROOT = Path(__file__).parent
MODEL_DIGEST = "3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597"


def cases(holdout=False):
    scenario = None
    for name in ("holdout.txt", "holdout2.txt") if holdout else ("cases.txt", "more_cases.txt"):
        for row in (ROOT / name).read_text(encoding="utf-8-sig").splitlines():
            if not row or row.startswith("#"):
                continue
            if row.startswith("@"):
                if scenario:
                    yield scenario
                scenario = {"name": row[1:], "events": [], "questions": []}
            elif row.startswith("?"):
                refs, prompt, *options = row[1:].split("|")
                assert len(options) == 4
                scenario["questions"].append(([int(r) for r in refs.split(",")], prompt, options))
            else:
                scenario["events"].append(row)
    if scenario:
        yield scenario


def populate(db, scenario, seed, holdout=False):
    rng = random.Random(100 + seed)
    side = (
        (ROOT / ("holdout_side.txt" if holdout else "side.txt"))
        .read_text(encoding="utf-8-sig")
        .splitlines()
    )
    rng.shuffle(side)
    events = scenario["events"]
    locations = set(rng.sample(range(len(events) + len(side)), len(side)))
    mapping = {}
    main = iter(enumerate(events, 1))
    for idx in range(len(events) + len(side)):
        if idx in locations:
            ref, row = None, side.pop()
        else:
            ref, row = next(main)
        if row.startswith("~"):
            key, speaker, text = row[1:].split("|")
            item = db.correct(Correction(target=mapping[int(key)], speaker=speaker, text=text))
        else:
            speaker, text = row.split("|")
            kind = "evidence" if speaker.startswith("!") else "line"
            item = db.observe(
                Observation(visible=True, speaker=speaker.lstrip("!"), kind=kind, text=text)
            )
        if ref:
            mapping[ref] = item["seq"]
    return mapping


def choice_prompt(ctx, question, answers):
    choices = "\n".join(a + ". " + s for a, s in zip("ABCD", answers))
    return (
        f"<|im_start|>system\n{RULES}\n本轮是四选一测试，直接回答选项字母，不解释或标注出处。<|im_end|>\n"
        f"<|im_start|>user\n已见记录\n{ctx}\n\n问题：{question}\n{choices}<|im_end|>\n"
        "<|im_start|>assistant\n"
    )


class OfflineModel:
    def __init__(self, path):
        from llama_cpp import Llama

        with path.open("rb") as fh:
            if hashlib.file_digest(fh, "sha256").hexdigest() != MODEL_DIGEST:
                raise ValueError("GGUF 与基准模型不匹配")
        self.llm = Llama(
            str(path),
            n_ctx=4096,
            n_batch=512,
            n_threads=5,
            n_threads_batch=7,
            seed=906,
            verbose=False,
        )
        self.tokens = [self.llm.tokenize(c.encode(), add_bos=False) for c in "ABCD"]
        assert all(len(t) == 1 for t in self.tokens)
        self.last = []

    def choose(self, prompt):
        llm = self.llm
        ids = llm.tokenize(prompt.encode(), add_bos=False, special=True)
        if len(ids) > llm.n_ctx() - 1:
            raise ValueError("题目过长")
        # KV reuse for identical token prefixes. Count the full logical prompt for each question.
        shared = llm.longest_token_prefix(self.last, ids[:-1])
        llm.n_tokens = shared
        llm.eval(ids[shared:])
        self.last = ids
        scores = llm._ctx.get_logits()  # pinned llama-cpp-python 0.3.19, most recent token
        scores = [float(scores[t[0]]) for t in self.tokens]
        assert len(set(scores)) > 1
        return "ABCD"[scores.index(max(scores))], len(ids)


def evaluate(model_path=None, outfile=None, holdout=False):
    import tiktoken

    tok = tiktoken.get_encoding("o200k_base")

    def cost(text):
        return len(tok.encode_ordinary(text))

    model = OfflineModel(model_path) if model_path else None
    total_history = total_delta = 0
    records = []
    start = time.perf_counter()
    for i, scenario in enumerate(cases(holdout)):
        with tempfile.TemporaryDirectory() as tmp:
            db = Ledger(Path(tmp) / "test.db")
            refs = populate(db, scenario, i, holdout)
            raw = db.sync("0", 100)["events"]
            for j in range(0, len(raw), 4):
                # Compare against a strong baseline: exact same compact text, no verbose JSON.
                end = min(j + 4, len(raw))
                rows = [dict(e) for e in raw[:end]]
                for e in rows:
                    if (e["superseded_by"] or 0) > end:
                        e["superseded_by"] = None
                total_history += cost("\n".join(map(line, rows)))
                delta = db.sync(f"1:{j}", 4)
                delta["events"] = rows[j:end]
                delta["has_more"] = False
                total_delta += cost(render_sync(delta))
            rows = []
            for n, (gold, q, answers) in enumerate(scenario["questions"]):
                rng = random.Random(908 + i * 100 + n)
                shuffled = answers[:]
                rng.shuffle(shuffled)
                label = "ABCD"[shuffled.index(answers[0])]
                full = packet(db, q, full=True)
                lean = packet(db, q)
                missing = [x for x in gold if refs[x] not in lean["ids"]]
                row = {
                    "case": scenario["name"],
                    "q": n + 1,
                    "expected": label,
                    "missing_evidence": missing,
                    "mode": lean["mode"],
                    "kept": lean["kept"],
                    "total": lean["total"],
                }
                rows.append(
                    (
                        row,
                        choice_prompt(full["text"], q, shuffled),
                        choice_prompt(lean["text"], q, shuffled),
                    )
                )
            for idx, name in enumerate(("full", "lean"), 1):
                for item in rows:
                    row = item[0]
                    p = item[idx]
                    row[name + "_o200k"] = cost(p)
                    if model:
                        ans, tokens = model.choose(p)
                        row[name + "_answer"] = ans
                        row[name + "_tokens"] = tokens
                        row[name + "_correct"] = ans == row["expected"]
                        print(
                            row["case"],
                            row["q"],
                            name,
                            ans,
                            row["expected"],
                            tokens,
                            f"{time.perf_counter() - start:.1f}s",
                            flush=True,
                        )
            records.extend(row[0] for row in rows)
    n = len(records)
    summary = {
        "questions": n,
        "all_evidence": sum(not r["missing_evidence"] for r in records),
        "mcp_full_history_o200k": total_history,
        "mcp_delta_o200k": total_delta,
        "mcp_saved_pct": round(100 * (1 - total_delta / total_history), 2),
    }
    for name in ("full", "lean"):
        summary[name + "_o200k"] = sum(r[name + "_o200k"] for r in records)
        if model:
            summary[name + "_tokens"] = sum(r[name + "_tokens"] for r in records)
            summary[name + "_correct"] = sum(r[name + "_correct"] for r in records)
    summary["saved_o200k_pct"] = round(100 * (1 - summary["lean_o200k"] / summary["full_o200k"]), 2)
    if model:
        full = summary["full_correct"]
        lean = summary["lean_correct"]
        lost = sum(r["full_correct"] and not r["lean_correct"] for r in records)
        gained = sum(r["lean_correct"] and not r["full_correct"] for r in records)
        summary.update(
            model="Qwen3-4B-Instruct-2507 Q4_K_M",
            sha256=MODEL_DIGEST,
            relative_loss_pct=round(100 * (full - lean) / full, 2) if full else None,
            lost=lost,
            gained=gained,
            paired_loss_pct=round(100 * lost / full, 2) if full else None,
            saved_pct=round(100 * (1 - summary["lean_tokens"] / summary["full_tokens"]), 2),
            passed=bool(
                full and 10 * lost < full and summary["lean_tokens"] < summary["full_tokens"]
            ),
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if outfile:
        outfile.write_text(
            json.dumps({"summary": summary, "items": records}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return summary, records


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--holdout", action="store_true")
    args = ap.parse_args()
    scores, items = evaluate(args.model, args.out, args.holdout)
    if not args.model:
        print(
            "证据未齐",
            [(r["case"], r["q"], r["missing_evidence"]) for r in items if r["missing_evidence"]],
        )
    if scores.get("passed") is False:
        raise SystemExit(1)
