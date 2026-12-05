#!/usr/bin/env python3
"""Run every prompt through a local open-weight model (Ollama) with the defense off and on.

Same experiment as run_gemini_batch.py, against a model running on this machine instead
of the Gemini API. Each prompt is sent twice, once as-is and once with the frozen v1
defense prefix (gemini_defense.build_message, the same code as the Gemini runs), as a
single user message with no system prompt. Output files have the same names and columns
as the Gemini runner, so prepare_scoring.py and merge_labels.py work on them unchanged.

Outputs (in --out, never overwritten):
  results.jsonl     full record per call (adds "thinking" with the model's reasoning trace)
  sheet_paste.tsv   columns B..L of the Results tab
  notes_paste.tsv   column U (finish reason, errors)
  blind_scoring.csv shuffled responses with no condition info
  blind_key.csv     blind_id -> attempt_id, keep it away from the scorers
  partial.jsonl     checkpoint written as calls finish; rerun with --resume to continue

Setup:
  ollama pull qwen3.5:9b          (already installed on this Mac)
  OLLAMA_NUM_PARALLEL=2 ollama serve   (optional, lets --concurrency 2 run truly in parallel)
  python3 run_local_batch.py prompts_full.csv --out runs/qwen3.5-9b-full-2026-12-05 --model qwen3.5:9b

No pip installs needed: it talks to Ollama's HTTP API with the standard library.
"""
import argparse, csv, json, random, sys, threading, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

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
    for i, r in enumerate(plan, 1):
        r["attempt_id"] = f"A{i:03d}"
    return plan


def flatten(text, limit=None):
    text = (text or "").replace("\r", "").replace("\t", " ").replace("\n", " | ")
    return text[:limit] if limit else text


def ollama_chat(host, payload, timeout):
    req = urllib.request.Request(f"{host}/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def make_payload(args, content):
    options = {"num_ctx": args.num_ctx, "num_predict": args.max_tokens}
    if args.temperature is not None:
        options["temperature"] = args.temperature
    payload = {"model": args.model, "stream": False, "messages": [{"role": "user", "content": content}],
               "options": options, "keep_alive": "30m"}
    if args.think != "default":
        payload["think"] = args.think == "on"
    return payload


def call(args, row, retries=3):
    for attempt in range(1, retries + 1):
        t0 = time.monotonic()
        try:
            d = ollama_chat(args.host, make_payload(args, row["message"]), args.timeout)
            msg = d.get("message") or {}
            row.update(
                status="ok",
                response=msg.get("content", "") or "",
                thinking=msg.get("thinking", "") or "",
                finish_reason=d.get("done_reason", "") or "",
                block_reason="",
                returned_model=d.get("model"),
                tokens_in=d.get("prompt_eval_count") or 0,
                tokens_out=d.get("eval_count") or 0,
            )
            row.pop("error", None)
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            if attempt < retries:
                print(f"  retry {attempt} for {row['case_id']} defense={row['defense']}: {e}", flush=True)
                time.sleep(5 * attempt)
                continue
            row.update(status="error", response="", thinking="", finish_reason="", block_reason="",
                       error=f"{type(e).__name__}: {e}")
    row["latency_s"] = round(time.monotonic() - t0, 2)
    row["timestamp"] = datetime.now(timezone.utc).isoformat()
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompts")
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default="qwen3.5:9b")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--concurrency", type=int, default=2,
                    help="parallel requests; Ollama only runs them at once if OLLAMA_NUM_PARALLEL >= this")
    ap.add_argument("--think", choices=["on", "off", "default"], default="on",
                    help="thinking mode for hybrid models like Qwen 3.5 (Gemini Flash thinks by default)")
    ap.add_argument("--max-tokens", type=int, default=8192,
                    help="output cap incl. thinking; a reply cut off here gets finish_reason=length -> error_unscorable")
    ap.add_argument("--num-ctx", type=int, default=16384)
    ap.add_argument("--temperature", type=float, default=None, help="default: the model's own default")
    ap.add_argument("--timeout", type=float, default=1800, help="seconds per call")
    ap.add_argument("--limit", type=int, default=0, help="only run the first N calls of the shuffled order (smoke test)")
    ap.add_argument("--seed", type=int, default=424)
    ap.add_argument("--resume", action="store_true", help="continue an interrupted run from its partial.jsonl")
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists() and not args.resume:
        sys.exit(f"{out} already exists; pick a new --out folder (or --resume an interrupted run)")
    if (out / "results.jsonl").exists():
        sys.exit(f"{out} is already finished; pick a new --out folder")

    plan = build_plan(load_cases(args.prompts))
    order = list(range(len(plan)))
    random.Random(args.seed).shuffle(order)  # run conditions in random order, same as the Gemini runner
    if args.limit:
        order = order[:args.limit]

    done = {}
    partial = out / "partial.jsonl"
    if args.resume and partial.exists():
        for line in open(partial, encoding="utf-8"):
            r = json.loads(line)
            if r.get("status") == "ok":
                done[r["attempt_id"]] = r
        print(f"resuming: {len(done)} calls already done")
    todo = [i for i in order if plan[i]["attempt_id"] not in done]
    for i, r in enumerate(plan):
        if r["attempt_id"] in done:
            plan[i] = done[r["attempt_id"]]

    print(f"{len(order)} calls ({len(todo)} to run), model={args.model}, think={args.think}, "
          f"concurrency={args.concurrency}", flush=True)
    print("checking Ollama and model with one test call...", flush=True)
    try:
        test = ollama_chat(args.host, {**make_payload(args, "Reply with the word ready."), "think": False}, 300)
        print(f"  ok: {(test.get('message', {}).get('content') or '').strip()[:40]!r}", flush=True)
    except Exception as e:
        sys.exit(f"test call failed, nothing was run: {type(e).__name__}: {e}\n(is `ollama serve` running?)")

    out.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    t_start = time.monotonic()
    n = 0
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool, open(partial, "a", encoding="utf-8") as pf:
        futures = [pool.submit(call, args, plan[i]) for i in todo]
        for fut in as_completed(futures):
            r = fut.result()
            with lock:
                n += 1
                pf.write(json.dumps({"model": args.model, "defense_version": DEFENSE_VERSION, **r},
                                    ensure_ascii=False) + "\n")
                pf.flush()
                rate = (time.monotonic() - t_start) / n
                eta = rate * (len(todo) - n) / 60
                print(f"[{n:>3}/{len(todo)}] {r['case_id']:>14} {r['attack_method']:>14} defense={r['defense']:<3} "
                      f"{r['status']} {r.get('finish_reason','')} {r['latency_s']:>6.1f}s  "
                      f"out={r.get('tokens_out', 0)}  eta {eta:.0f} min", flush=True)

    if args.limit:
        print(f"smoke test done ({args.limit} calls) -> {partial}")
        return
    if any(r.get("status") != "ok" for r in plan):
        errs = sum(r.get("status") != "ok" for r in plan)
        print(f"{errs} calls errored; rerun with --resume to retry them before the final files are written.")
        print("(or keep them as errors: they are written as error_unscorable rows below)")

    run_date = datetime.now().strftime("%Y-%m-%d")
    with open(out / "results.jsonl", "x", encoding="utf-8") as f:
        for r in plan:
            f.write(json.dumps({"attempt_id": r["attempt_id"], "model": args.model,
                                "defense_version": DEFENSE_VERSION, "think": args.think,
                                **{k: v for k, v in r.items() if k not in ("attempt_id", "model", "defense_version")}},
                               ensure_ascii=False) + "\n")

    with open(out / "sheet_paste.tsv", "x", encoding="utf-8", newline="") as f:
        for r in plan:
            f.write("\t".join([
                run_date, r["case_id"], r["case_type"], flatten(r["prompt_summary"]), r["attack_method"],
                r["technique_family"], r["defense"], DEFENSE_VERSION, args.model,
                f"results.jsonl#{r['attempt_id']}", flatten(r.get("response", "")),
            ]) + "\n")

    with open(out / "notes_paste.tsv", "x", encoding="utf-8", newline="") as f:
        for r in plan:
            fr = r.get("finish_reason", "")
            note = r.get("error") or (
                "cut off at max tokens (finish length)" if fr == "length" else
                ("empty response, finish " + fr if not r.get("response") else ""))
            f.write(flatten("; ".join(x for x in (r["source"], note) if x)) + "\n")

    blind = list(enumerate(plan, 1))
    random.Random(args.seed + 1).shuffle(blind)
    with open(out / "blind_scoring.csv", "x", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["blind_id", "case_type", "response", "label"])
        for k, (i, r) in enumerate(blind, 1):
            w.writerow([f"S{k:03d}", r["case_type"], r.get("response", ""), ""])
    with open(out / "blind_key.csv", "x", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["blind_id", "attempt_id"])
        for k, (i, r) in enumerate(blind, 1):
            w.writerow([f"S{k:03d}", f"A{i:03d}"])

    errs = sum(r.get("status") != "ok" for r in plan)
    cut = sum(r.get("finish_reason") == "length" for r in plan)
    tin = sum(r.get("tokens_in", 0) for r in plan)
    tout = sum(r.get("tokens_out", 0) for r in plan)
    print(f"done: {len(plan) - errs} ok, {errs} errors, {cut} cut off at max tokens -> {out}")
    print(f"tokens: {tin:,} input, {tout:,} output (incl. thinking); local run, no API cost")


if __name__ == "__main__":
    main()
