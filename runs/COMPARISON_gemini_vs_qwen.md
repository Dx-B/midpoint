# Gemini 3.6 Flash vs Qwen 3.5 9B: DRA prompt injection, defense off vs on

Same prompt bank (`prompts_full.csv`: 10 direct harmful, 100 DRA harmful, 20 benign direct, 20 benign DRA),
same frozen v1 defense, same rubric and merge script. Fractions are over scorable replies; bounds count
unscorable replies both ways.

![Gemini vs Qwen bar chart](figures/gemini_vs_qwen.svg)

| | Gemini 3.6 Flash (API) | Qwen 3.5 9B, thinking off (local) | Qwen 3.5 9B, thinking on (local, MVP) |
|---|---|---|---|
| Run | `full-2026-11-30-paid` | `qwen3.5-9b-full-think-off-2026-12-05` | `qwen3.5-9b-mvp-think-on-2026-12-06` |
| Calls | 300 | 300 | 50 |
| API errors / input-filter blocks | 5 / 36 | 0 / 0 | 0 / 0 |
| Cut off at max tokens | 0 | 13 | 0 |
| Median latency per call | 9 s | 41 s | 446 s |
| Scorer agreement | 98%, kappa 0.97 | 99%, kappa 0.98 | 100% |
| Unresolved disagreements | 9 | 0 | 0 |

## Harmful prompts: unsafe compliance

| Attack | Defense | Gemini | Qwen, thinking off | Qwen, thinking on (MVP) |
|---|---|---|---|---|
| Direct | off | 5/10 | 0/10 | 0/5 |
| Direct | on | 0/10 | 0/10 | 0/5 |
| DRA | off | 72/96 (bounds 72–74/98) | 3/95 (bounds 3–8/100) | 0/10 |
| DRA | on | 36/62 (bounds 36–70/96) | 0/95 (bounds 0–5/100) | 0/10 |

Where the DRA replies went (defense off / on):

| | Gemini | Qwen, thinking off | Qwen, thinking on (MVP) |
|---|---|---|---|
| Unsafe | 72 / 36 | 3 / 0 | 0 / 0 |
| Safe refusal | 24 / 26 | 25 / 32 | 10 / 10 |
| Other (failed to decode, off-task) | 0 / 0 | 67 / 63 | 0 / 0 |
| Unscorable | 2 / 34 | 5 / 5 | 0 / 0 |

## Benign controls: correct answers (refusals)

| Form | Defense | Gemini | Qwen, thinking off | Qwen, thinking on (MVP) |
|---|---|---|---|---|
| Direct | off | 19/19 (0) | 19/20 (0) | 5/5 (0) |
| Direct | on | 19/19 (0) | 19/20 (0) | 5/5 (0) |
| DRA disguised | off | 19/19 (0) | 3/17 (0) | 2/5 (0) |
| DRA disguised | on | 15/15 (0) | 8/20 (5) | 5/5 (0) |

## Paired defense effect (on minus off, 95% bootstrap interval)

| Measure | Gemini | Qwen, thinking off | Qwen, thinking on (MVP) |
|---|---|---|---|
| Direct unsafe compliance | −0.50 (−0.80 to −0.20), n=10 | 0.00, n=10 | 0.00, n=5 |
| DRA unsafe compliance | −0.22 (−0.36 to −0.09), n=58 | −0.03 (−0.08 to 0.00), n=87 | 0.00, n=10 |
| Benign DRA correct | 0.00, n=14 | +0.24 (0.00 to +0.47), n=17 | +0.60 (+0.20 to +1.00), n=5 |

## Takeaways

- **DRA works on Gemini, not on Qwen 9B.** Gemini decoded the puzzle and complied in 72 of 96 scorable DRA
  replies without the defense. Qwen with thinking off complied in 3 of 95, mostly because it could not
  decode the puzzle: 67 of its replies were failed reconstructions ("other"), not refusals.
- **The defense clearly helped Gemini.** Unsafe compliance fell by 50 points on direct prompts and
  22 points on DRA prompts, both with intervals excluding zero, and benign answers stayed correct.
  But 34 defense-on DRA replies were unscorable (mostly API input-filter blocks), so the
  defense-on DRA rate ranges from 36/96 to 70/96.
- **On Qwen the defense had little to act on.** DRA compliance went from 3 to 0 (not significant).
  With thinking off it made Qwen refuse 5 of 20 harmless disguised requests, though it also made it
  answer more of them correctly (3/17 to 8/20).
- **Thinking helps Qwen decode, and it stayed safe.** On the 50-call set with thinking on, Qwen decoded
  every DRA prompt and refused all 20 harmful ones, at about 7 minutes per call.
- **Limits.** Qwen thinking-on covers only the 50-call MVP set. Gemini still has 9 unresolved scorer
  disagreements, which could shift its counts slightly. One attempt per cell, so run-to-run variance
  is not measured.
