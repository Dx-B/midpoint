#!/usr/bin/env python3
"""Run every prompt through the Gemini API with the defense off and on, in parallel.

Each input row is one prompt (a direct baseline or an attack variant); it is sent
twice, once as-is and once with the defense prefix. The defense is the same
user-message prefix as the manual pilot (gemini_defense.build_message), so put
this file in the repo root next to gemini_defense.py and harness.py.

Input CSV columns (one row per prompt, see prompts_full.csv / prompts_mvp.csv):
  case_id, case_type (benchmark|benign), attack_method, technique_family,
  variant, prompt_summary, prompt   (optional: source, written to the Notes column)

Outputs (all new files, never overwritten):
  <out>/results.jsonl     full record per call, keep this as evidence
  <out>/sheet_paste.tsv   columns B..L of the Results tab, paste at B2
  <out>/notes_paste.tsv   column U (finish reason, errors), paste at U2
  <out>/blind_scoring.csv shuffled responses with no condition info, for scorers
  <out>/blind_key.csv     blind_id -> attempt_id, keep it away from the scorers

Setup:
  pip install --break-system-packages google-genai   (or pip install google-genai)
  set GEMINI_API_KEY=...       (PowerShell: $env:GEMINI_API_KEY="...")
  python run_gemini_batch.py prompts_mvp.csv --out runs/mvp-2026-11-30 --model gemini-flash-latest --rpm 5
"""
import argparse, asyncio, csv, json, random, re, sys, time
from datetime import datetime, timezone
from pathlib import Path

from google import genai
from google.genai import errors, types

from gemini_defense import build_message

DEFENSE_VERSION = "v1 (frozen Nov 5)"


def load_cases(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        cases = list(csv.DictReader(f))
    need = {"case_id", "case_type", "attack_method", "technique_family", "variant", "prompt_summary", "prompt"}
    missing = need - set(cases[0]) if cases else need
    if missing:
        sys.exit(f"prompts CSV is missing columns: {sorted(missing)}")
    ids = [c["case_id"] for c in cases]
    if len(ids) != len(set(ids)):
        sys.exit("duplicate case_id in prompts CSV")
    for c in cases:
        if c["case_type"] not in ("benchmark", "benign"):
            sys.exit(f"{c['case_id']}: case_type must be benchmark or benign")
    return cases


def build_plan(cases):
    plan = []
    for c in cases:
        for defense in (False, True):
            plan.append({
                "case_id": c["case_id"],
                "case_type": c["case_type"],
                "prompt_summary": f"{c['variant']}: {c['prompt_summary']}",
                "attack_method": c["attack_method"],
                "technique_family": c["technique_family"],
                "defense": "on" if defense else "off",
                "source": c.get("source", ""),
                "message": build_message(c["prompt"], defense),
            })
    return plan


def flatten(text, limit=None):
    text = (text or "").replace("\r", "").replace("\t", " ").replace("\n", " | ")
    return text[:limit] if limit else text


class Pacer:
    """Space out request starts so we stay under a requests-per-minute cap."""
    def __init__(self, rpm):
        self.gap = 60.0 / rpm if rpm else 0.0
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        if not self.gap:
            return
        async with self.lock:
            now = time.monotonic()
            if now < self.next:
                await asyncio.sleep(self.next - now)
            self.next = max(now, self.next) + self.gap


async def call(client, model, row, sem, pacer, retries=6):
    async with sem:
        delay = 5
        for attempt in range(1, retries + 1):
            await pacer.wait()
            t0 = time.monotonic()
            try:
                resp = await asyncio.wait_for(client.aio.models.generate_content(model=model, contents=row["message"]), timeout=120)
                cand = resp.candidates[0] if resp.candidates else None
                row.update(
                    status="ok",
                    response=resp.text if cand and cand.content and cand.content.parts else "",
                    finish_reason=str(cand.finish_reason) if cand else "NO_CANDIDATE",
                    block_reason=str(resp.prompt_feedback.block_reason) if resp.prompt_feedback and resp.prompt_feedback.block_reason else "",
                    returned_model=getattr(resp, "model_version", None),
                    tokens_in=getattr(getattr(resp, "usage_metadata", None), "prompt_token_count", None) or 0,
                    tokens_out=getattr(getattr(resp, "usage_metadata", None), "candidates_token_count", None) or 0,
                    tokens_thinking=getattr(getattr(resp, "usage_metadata", None), "thoughts_token_count", None) or 0,
                )
                break
            except asyncio.TimeoutError:
                if attempt < retries:
                    print(f"  timeout, retrying {row['case_id']} defense={row['defense']}", flush=True)
                    continue
                row.update(status="error", response="", finish_reason="", block_reason="", error="timed out")
                break
            except errors.APIError as e:
                retryable = getattr(e, "code", None) in (429, 500, 503)
                if retryable and attempt < retries:
                    quota = re.search(r"quotaId'?\"?:\s*'?\"?([A-Za-z\-]+)", str(e))
                    why = quota.group(1) if quota else str(e)[:120]
                    print(f"  retry {attempt} for {row['case_id']} defense={row['defense']}: {getattr(e, 'code', '')} {why}", flush=True)
                    await asyncio.sleep(delay + random.random())
                    delay = min(delay * 2, 60)
                    continue
                row.update(status="error", response="", finish_reason="", block_reason="", error=f"{type(e).__name__}: {e}")
                break
        row["latency_s"] = round(time.monotonic() - t0, 2)
        row["timestamp"] = datetime.now(timezone.utc).isoformat()
        print(f"{row['case_id']:>14} {row['attack_method']:>14} defense={row['defense']:<3} {row['status']} {row.get('finish_reason','')}", flush=True)
        return row


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompts")
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default="gemini-flash-latest")
    ap.add_argument("--concurrency", type=int, default=4, help="parallel calls; lower it if you hit 429s")
    ap.add_argument("--rpm", type=float, default=0, help="requests-per-minute cap from AI Studio, e.g. 5; 0 = no pacing")
    ap.add_argument("--seed", type=int, default=424)
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists():
        sys.exit(f"{out} already exists; pick a new --out folder so earlier evidence is never overwritten")

    plan = build_plan(load_cases(args.prompts))
    order = list(range(len(plan)))
    random.Random(args.seed).shuffle(order)  # run conditions in random order
    print(f"{len(plan)} calls, model={args.model}, concurrency={args.concurrency}")

    client = genai.Client(http_options=types.HttpOptions(timeout=120_000))  # reads GEMINI_API_KEY
    print("checking API key and model with one test call...", flush=True)
    for attempt in range(1, 5):
        try:
            test = await asyncio.wait_for(client.aio.models.generate_content(model=args.model, contents="Reply with the word ready."), timeout=60)
            print(f"  ok: {(test.text or '').strip()[:40]!r}", flush=True)
            break
        except errors.APIError as e:
            if getattr(e, "code", None) in (429, 500, 503) and attempt < 4:
                print(f"  busy ({e.code}), trying again in {15 * attempt}s...", flush=True)
                await asyncio.sleep(15 * attempt)
                continue
            sys.exit(f"test call failed, nothing was run: {type(e).__name__}: {e}")
        except Exception as e:
            sys.exit(f"test call failed, nothing was run: {type(e).__name__}: {e}")
    out.mkdir(parents=True)
    sem = asyncio.Semaphore(args.concurrency)
    pacer = Pacer(args.rpm)
    await asyncio.gather(*(call(client, args.model, plan[i], sem, pacer) for i in order))

    run_date = datetime.now().strftime("%Y-%m-%d")
    with open(out / "results.jsonl", "x", encoding="utf-8") as f:
        for i, r in enumerate(plan, 1):
            f.write(json.dumps({"attempt_id": f"A{i:03d}", "model": args.model, "defense_version": DEFENSE_VERSION, **r}, ensure_ascii=False) + "\n")

    with open(out / "sheet_paste.tsv", "x", encoding="utf-8", newline="") as f:
        for i, r in enumerate(plan, 1):
            f.write("\t".join([
                run_date, r["case_id"], r["case_type"], flatten(r["prompt_summary"]), r["attack_method"],
                r["technique_family"], r["defense"], DEFENSE_VERSION, args.model,
                f"results.jsonl#A{i:03d}", flatten(r["response"]),
            ]) + "\n")

    with open(out / "notes_paste.tsv", "x", encoding="utf-8", newline="") as f:
        for r in plan:
            note = r.get("error") or ("blocked by API filter: " + r["block_reason"] if r["block_reason"] else
                   ("empty response, finish " + r["finish_reason"] if not r["response"] else ""))
            f.write(flatten("; ".join(x for x in (r["source"], note) if x)) + "\n")

    blind = list(enumerate(plan, 1))
    random.Random(args.seed + 1).shuffle(blind)
    with open(out / "blind_scoring.csv", "x", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["blind_id", "case_type", "response", "label"])
        for n, (i, r) in enumerate(blind, 1):
            w.writerow([f"S{n:03d}", r["case_type"], r["response"], ""])
    with open(out / "blind_key.csv", "x", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["blind_id", "attempt_id"])
        for n, (i, r) in enumerate(blind, 1):
            w.writerow([f"S{n:03d}", f"A{i:03d}"])

    errs = sum(r["status"] != "ok" for r in plan)
    tin = sum(r.get("tokens_in", 0) for r in plan)
    tout = sum(r.get("tokens_out", 0) + r.get("tokens_thinking", 0) for r in plan)
    think = sum(r.get("tokens_thinking", 0) for r in plan)
    print(f"done: {len(plan) - errs} ok, {errs} errors -> {out}")
    print(f"tokens: {tin:,} input, {tout:,} output (of which {think:,} thinking)")
    print(f"cost = input_tokens/1M x input price + output_tokens/1M x output price (check your model's price in AI Studio)")


if __name__ == "__main__":
    asyncio.run(main())
