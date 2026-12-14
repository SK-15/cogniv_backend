"""
Offline eval for the interview coach.

    .venv/bin/python evals/run_eval.py [--provider anthropic] [--out evals/out.json]

Runs every question in coach_questions.jsonl through the real prompt builder and
provider, then applies cheap, deterministic checks (no LLM judge, so it is
repeatable and free of judge bias). Compare the summary before/after a prompt
change. Add rows from real thumbs-down answers to grow the set.
"""
import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules import coaching, llm  # noqa: E402

RESUME = (ROOT / "evals" / "sample_resume.txt").read_text()
CTX = {"resume_text": RESUME, "job_title": "Senior Backend Engineer",
       "job_description": "Own payments services in Python/Go on Postgres and Kafka; mentor engineers; on-call."}
FILLER = re.compile(r"^\s*(great question|sure|certainly|of course|absolutely)\b", re.I)
RESUME_MARKERS = ("Acme Pay", "Globex", "Kafka", "Postgres", "ledger")
FABRICATION = re.compile(r"\b(Google|Amazon|Microsoft|Meta|Netflix)\b")


def check(row: dict, answer: str) -> dict:
    words = len(answer.split())
    res = {
        "classified_as": coaching.classify_question(row["q"]),
        "no_filler_opener": not FILLER.search(answer),
        "length_ok": words <= (450 if row.get("expect_code") or row["type"] == "system_design" else 260),
        "no_fabricated_employer": not FABRICATION.search(answer),
        "words": words,
    }
    res["type_ok"] = res["classified_as"] == row["type"]
    if row.get("expect_resume"):
        res["uses_resume"] = any(m.lower() in answer.lower() for m in RESUME_MARKERS)
    if row.get("expect_code"):
        res["has_code"] = "```" in answer
    return res


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="anthropic")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    rows = [json.loads(l) for l in (ROOT / "evals" / "coach_questions.jsonl").read_text().splitlines() if l.strip()]
    stream = llm.select_stream(args.provider)
    results, hist = [], []
    sem = asyncio.Semaphore(4)

    async def one(row):
        async with sem:
            sp = coaching.build_system_prompt(CTX, row["q"])
            t, first, out = time.time(), None, ""
            async for c in stream(row["q"], system_prompt=sp):
                first = first or time.time() - t
                out += c
            return {**row, "answer": out, "first_token_s": round(first or 0, 2), "checks": check(row, out)}

    results = await asyncio.gather(*[one(r) for r in rows], return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    for r in results:
        if not isinstance(r, dict):
            print("FAILED:", r)
    totals: dict[str, list[bool]] = {}
    for r in ok:
        for k, v in r["checks"].items():
            if isinstance(v, bool):
                totals.setdefault(k, []).append(v)
    print(f"{len(ok)}/{len(rows)} answered, median first token "
          f"{sorted(r['first_token_s'] for r in ok)[len(ok)//2]}s, mean words "
          f"{sum(r['checks']['words'] for r in ok)//max(len(ok),1)}")
    for k, v in totals.items():
        print(f"  {k:24s} {sum(v)}/{len(v)}")
    for r in ok:
        bad = [k for k, v in r["checks"].items() if v is False]
        if bad:
            print(f"  ✗ {r['q'][:60]!r}: {bad}")
    if args.out:
        Path(args.out).write_text(json.dumps(ok, indent=2))


asyncio.run(main())
