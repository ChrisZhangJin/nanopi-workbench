# code-ev-02: second real E+V round on the textstats code task (fixed workbench, docker runner)

## Facts

- Command: `python3 -B nanopi_roles.py --nanopi-bin "$(command -v nanopi)" --root /tmp/code-ev-02` → driver exit **0**,
  wall 2m11s. nanopi 0.19.2, model `anthropic/claude-opus-5-5`. All 3 wakes `status=completed`, `finish_reason=stop`.
  No retry, no timeout, no config error. Stop: `awaiting_decision`.
- Same bounds as round 1: `max_candidates 3`, ≤10 wakes, `--max-turns 40`, `--token-budget 600000`, 900 s, no `--tools`, no `--model`.
- Timeline (ledger): task_submitted(human) → acceptance_frozen(V) → candidate_ready(E, 1) → evidence_ready(runner) → awaiting_decision(V).
  No verdict_fail, no second candidate.
- V freeze: no 30 s `wb` timeout. `acceptance_frozen` committed on the first call. Public collected 12, holdout collected 18,
  discovery `docker`. The orchestrator's replay path was not needed.
- Evidence (attempt 1): status `ok`; public run 12, exit 0, 0 failures; holdout run 18, passed, 0 failed.
  Candidate sha256 `5426a641…`.
- V's acceptance: wrote its own files, did not use the fixture's `acceptance/` (`test_public_words.py`, `test_holdout_edges.py`).
  Public `test_public_textstats.py`, private `test_holdout_textstats.py` (frozen sha256 `c389a59d…`, computed as `codetask.files_sha256`, 18 tests; text recovered from V's session heredoc and verified against that hash).
- Wake usage (`input` includes cache reads):

| role | wakes | model calls | input | cache read | cache write | output | wall |
|---|---|---|---|---|---|---|---|
| V | 2 | 13 | 293,818 | 240,796 | 39,256 | 4,520 | 86.6 s + 10.4 s |
| E | 1 | 8 | 186,989 | 176,526 | 10,445 | 2,047 | 29.8 s |

- `wb` calls per wake: V (wake 1) next 7, submit 4, ack 5, checkout 3, repo 6, say 1, show 1, submit-patch 1; E next 7, submit 3,
  ack 5, checkout 5, submit-patch 3, say 1, show 1; V (wake 3) next 7, submit 4, ack 5, checkout 1, say 1, show 1, submit-patch 1.
- Agent tool calls: 0 in all 3 wakes.
- Env names per wake (`env-names.json`, names only): 44 names in each wake, WB_* = `WB_TOKEN`, `WB_URL` only; NANOPI_* = `NANOPI_PROFILE` only.
  No `WB_WATCH_TOKEN` or `WB_ADMIN_TOKEN`. Observed for the real wakes this time.
- Leak scan, E transcripts and envelopes (wake-02) against V's private file (17 holdout-only test names, 19 assert lines): 0 hits in session, envelope, prompt, stderr.
  The only hit was `test_empty`, which is also in the public suite (E is shown that), so it is not a leak.
  No other role's token in any wake transcript or envelope (`leak_check`: own false, others none).
- Token value scan: no `WB_TOKEN` value in any summary, transcript, envelope, or env-names file.

## Comparison with code-ev-01

| | code-ev-01 | code-ev-02 |
|---|---|---|
| Driver exit / stop | 0 / awaiting_decision | 0 / awaiting_decision |
| Wakes (V/E) | 7 (4/3) | 3 (2/1) |
| Attempts | 3, all suites 0 tests | 1, public 12 / holdout 18 tests run |
| Verdicts | fail, fail, awaiting | none failed; fed holdout pass (`passed: true`) to V |
| Suite test counts | ran 0 (nested `tests/tests`) | ran >0 |
| V acceptance | own files, keys `tests/test_*.py` (wrong layout) | own files, bare keys, docker discovery 12/18 |
| Holdout caught a defect? | not measured (0 tests) | no (passed first time) |
| E retries | 3 (attempt 2 identical sha) | 0 |
| Duplicates rejected | n/a (not enforced then) | none occurred |
| E agent calls / memory | 0 / 1 remember | 0 / none |
| Input tokens V / E | 397k / 472k | 294k / 187k |
| Cache read V / E | 313k / 453k | 241k / 177k |
| Output tokens V / E | 6.8k / 7.5k | 4.5k / 2.0k |
| Holdout leak in E | none | none |
| Env names observed | not recorded | recorded (names only) |

## Interpretation (not measured)

- The fixed workbench works end to end: suites run, counts are non-zero, and the verdict reaches V as public plus holdout evidence.
- This round does not show that the holdout adds value. E's first candidate passed both suites, so there was no fail → retry
  for holdout feedback to shape. One sample, one fixture.
- E did not need retries, so "E's retries used feedback" is untested here.
- Cost is token counts only. No USD figure is computed.

## Remaining defects

- `test_nanopi_roles` intermittent failure (`1 != 0` on the wake exit code, 1 of 3 full runs in this session; 2 reruns passed). Not root-caused.
  A server-side `BrokenPipeError` traceback was printed in the same run, which may be related. Unproven.
- Cold docker discovery can exceed `wb`'s 30 s HTTP timeout (~22–35 s, from round 1). Not hit in this round (V freeze was normal).
  Not fixed in this step (brief forbids changing wb/server).
- Real-wake env separation verified by name only; the values were never recorded, by design.
- V's acceptance not reused from the fixture; V's private tests were not seen by E (as intended).
