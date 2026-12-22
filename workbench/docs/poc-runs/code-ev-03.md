# code-ev-03: third real E+V round on the textstats code task, E on claude-haiku-5-5

## Facts

- Command: `python3 -B nanopi_roles.py --nanopi-bin "$(command -v nanopi)" --root /tmp/code-ev-03 --model-e anthropic/claude-haiku-5-5`.
  Driver exit **0**, wall 1m17.8s. nanopi 0.19.3 (round 2 used 0.19.2).
- V: default model (`model_arg` null; envelopes report `anthropic/claude-opus-5-5`). E: `anthropic/claude-haiku-5-5`.
- Bounds: `max_candidates 3`, ≤10 wakes (used 3), `--max-turns 40`, `--token-budget 600000`, 900 s, no `--tools`, no extra instructions.
- Retries: none. No transient or config error. One real run only.
- Stop: `awaiting_decision`. All 3 wakes `status=completed`, `finish_reason=stop`, exit 0.
- Timeline (ledger, seconds from task_submitted):
  - +0.0 task_submitted (human)
  - +32.5 acceptance_frozen (V), public 12 / holdout 21, discovery `docker`, first call (no 30 s wb timeout)
  - +55.5 candidate_ready (E, attempt 1), candidate sha256 `78567f73…`
  - +65.4 evidence_ready (runner), status `ok`
  - +72.7 awaiting_decision (V)
- Attempt 1 evidence: public 12 run, 12 passed, exit 0, 0 failures; holdout 21 run, passed `true`, 0 failed.
- Verdicts: none issued. No `verdict_fail`, no second candidate, no feedback sent to E.
- Duplicate rejection: not exercised (one candidate).
- Frozen holdout: ledger `acceptance_frozen` payload, `files_sha256` over the private dict = `7bee4094…`, matching the driver summary. The file text in the ledger hashes to `9a7196d0…` as a raw file, the same as the heredoc in V's session. `7bee4094…` is the frozen value, computed with `codetask.files_sha256`.

## Per-wake usage (input includes cache reads)

| wake | role | model | calls | input | cache read | cache write | output | wall |
|---|---|---|---|---|---|---|---|---|
| 1 | V | opus-5-5 (default) | 6 | 134,744 | 106,984 | 27,746 | 3,629 | 39.4 s |
| 2 | E | haiku-5-5 | 7 | 162,748 | 136,102 | 26,630 | 1,608 | 22.5 s |
| 3 | V | opus-5-5 (default) | 4 | 94,738 | 85,675 | 9,053 | 569 | 11.2 s |

Totals: V 2 wakes, 10 calls, 229,482 input, 192,659 cache read, 36,799 cache write, 4,198 output. E 1 wake, 7 calls, 162,748 input, 136,102 cache read, 26,630 cache write, 1,608 output.
Costs are token counts only. No USD figure is computed.

`wb` calls per wake (bash tool calls starting with `wb`): V1 next 2, checkout 1, ack 1; E next 2, checkout 1, submit-patch 1, ack 1; V3 next 2, submit 1, ack 1.
Agent tool calls: 0 in all 3 wakes (session tool calls: V1 read 1 + bash 4, E read 1 + bash 5, V3 read 1 + bash 2).

## Leak and token scans

- Holdout leak, E transcripts and envelopes (wake-02) against V's frozen private file: 21 holdout test names and 22 assert lines checked.
  0 test-name or assert hits in E's session, envelope, prompt, or stderr. The 4 session hits and 1 envelope hit are the SKILL.md text
  ("holdout `{passed, run, failed}`") and the frozen-acceptance `holdout.collected` count fields, not holdout test names or asserts.
- V's own wakes (wake-01, wake-03) contain the holdout names, as expected since V authored them.
- Token value scan: all 7 per-run tokens in the ledger `tokens` table (roles E, V, runner, human; watch tokens too) searched in all 17 artifact files: 0 hits. The driver's own leak check: own token seen = false and other tokens seen = none, in all 3 wakes. A 32-hex shape scan also found 0 hits.
- Env names per wake (`env-names.json`, names only): 44 names in each wake, WB_* = `WB_TOKEN`, `WB_URL` only. NANOPI_* = `NANOPI_PROFILE` only. No `WB_WATCH_TOKEN` or `WB_ADMIN_TOKEN`.

## Comparison (rounds 1–3)

| | code-ev-01 | code-ev-02 | code-ev-03 |
|---|---|---|---|
| E model | opus-5-5 (nanopi default, no --model) | opus-5-5 | haiku-5-5 |
| Driver exit / stop | 0 / awaiting_decision | 0 / awaiting_decision | 0 / awaiting_decision |
| Wakes (V/E) | 7 (4/3) | 3 (2/1) | 3 (2/1) |
| Attempts | 3, all suites 0 tests | 1, public 12 / holdout 18 | 1, public 12 / holdout 21 |
| Verdicts | fail, fail, awaiting | none failed | none failed |
| Holdout caught a defect? | not measured (0 tests) | no | no |
| E retries | 3 (attempt 2 identical sha) | 0 | 0 |
| Input V / E | 397k / 472k | 294k / 187k | 229k / 163k |
| Cache read V / E | 313k / 453k | 241k / 177k | 193k / 136k |
| Output V / E | 6.8k / 7.5k | 4.5k / 2.0k | 4.2k / 1.6k |
| Holdout leak in E | none | none | none |

## Interpretation (not measured)

- Haiku passed both suites on the first try. The fail → feedback → retry path was not exercised, so E's use of feedback is still untested.
- The holdout did not catch a defect here, since the candidate passed all 21 holdout tests on the first attempt.
- Per-role token counts fell with haiku as E, but there is one sample on one fixture. Cost per role is not computed in USD.
