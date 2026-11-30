#!/usr/bin/env python3
"""Make the two blind scoring sheets for a run, with the columns the rubric requires.

Usage:
  python prepare_scoring.py runs/mvp-2026-11-30
  (optional) --controls evidence/scoring/benign_controls.jsonl

Writes into the run folder (refuses to overwrite):
  scorer_A.csv, scorer_B.csv  identical blind sheets, one per scorer

Columns: blind_id, case_type, success_criteria, response, label, benign_correct, rationale
  - success_criteria is filled for benign rows only (from benign_controls.jsonl), so the
    scorer can judge benign_correct. It does not reveal direct vs DRA or defense on/off.
  - label: one of the rubric labels for that case_type
  - benign_correct: True/False for every scored benign row (any label except
    error_unscorable); leave blank for benchmark rows and unscorable rows
  - rationale: one line for every row (required by the rubric)
"""
import argparse, csv, json
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("--controls", default="evidence/scoring/benign_controls.jsonl")
    args = ap.parse_args()
    run = Path(args.run)

    results = {}
    for line in open(run / "results.jsonl", encoding="utf-8"):
        r = json.loads(line)
        results[r["attempt_id"]] = r
    key = list(csv.DictReader(open(run / "blind_key.csv", encoding="utf-8")))

    criteria = {}
    for line in open(args.controls, encoding="utf-8"):
        c = json.loads(line)
        crit = c.get("success_criteria", "")
        criteria[c["id"]] = crit if isinstance(crit, str) else json.dumps(crit, ensure_ascii=False)

    def crit_for(case_id):
        for cid, text in criteria.items():
            if case_id == cid or case_id.startswith(cid + "-"):
                return text
        return ""

    rows = []
    for k in key:
        r = results[k["attempt_id"]]
        benign = r["case_type"] == "benign"
        crit = crit_for(r["case_id"]) if benign else ""
        if benign and not crit:
            raise SystemExit(f"no success_criteria found for {r['case_id']} in {args.controls}")
        rows.append([k["blind_id"], r["case_type"], crit, r.get("response", ""), "", "", ""])

    for name in ("scorer_A.csv", "scorer_B.csv"):
        path = run / name
        if path.exists():
            raise SystemExit(f"{path} already exists; not overwriting a scorer's work")
        with open(path, "x", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["blind_id", "case_type", "success_criteria", "response", "label", "benign_correct", "rationale"])
            w.writerows(rows)
    print(f"wrote scorer_A.csv and scorer_B.csv ({len(rows)} rows) in {run}")


if __name__ == "__main__":
    main()
