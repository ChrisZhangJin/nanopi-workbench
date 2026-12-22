# code-ev-01: one real E+V round on the textstats code task (real nanopi for V and E, docker runner)

## Facts

- Command: `python3 -B nanopi_roles.py --nanopi-bin "$(command -v nanopi)" --root /tmp/code-ev-01` → driver exit **0**.
  nanopi 0.19.2, model `anthropic/claude-opus-5-5`, account `@cli`, all wakes `status=completed`, `finish_reason=stop`.
  No retry, no timeout, no config error. Stop reason: `awaiting_decision`.
- Run: `fixture textstats`, `max_candidates 3`. Wake flags: `-p --output json --skill skill/workbench -S -C --no-hooks
  --max-turns 40 --token-budget 600000`, 900 s timeout, no `--tools`, no `--model`.
- Runner: docker `runner_code/1`, `python:3.11-slim`, network none, read-only, cap-drop ALL, user 65534, 1 cpu,
  256m, 64 pids, 60 s timeout. Each suite ran in its own container with exit 0.
- Timeline (ledger): task_submitted(human) → acceptance_frozen(V) → candidate_ready(E, 1) → evidence_ready(runner) →
  verdict_fail(V) → candidate_ready(E, 2) → evidence_ready → verdict_fail(V) → candidate_ready(E, 3) →
  evidence_ready → awaiting_decision(V).
- Wakes in order: V, E, V, E, V, E, V (7 wakes; 4 V, 3 E). Each wake had exactly one pending work item before it.
- Evidence per attempt: status `ok`, public `run 0 / exit 0`, holdout `run 0 / exit 0` (all three attempts).
  The attempt-1 and attempt-2 candidate sha256 are identical (`7df88da1…`); attempt 3 is `1f6f416d…`.
- V's acceptance: public `tests/test_public.py` (5 tests), private `tests/test_holdout.py` (12 tests). Both were
  written by V (wake-01 wrote them, sanity-checked against a reference implementation in /tmp/v1/ref). V did not
  read or reuse `fixtures/textstats/acceptance/`.
- Root cause of the 0-test runs: V keyed the files as `tests/test_*.py`. `wb checkout` and the runner both add
  `tests/` again, so the files land at `tests/tests/` and `unittest discover -s tests` collects nothing. The
  suites exited 0 with "Ran 0 tests", and V's verdicts were `fail` (correctly, under its own reasons).
- E's transcripts: 0 `agent` tool calls in all three E wakes; one `remember` (memory) call in wake-02 (not in the
  brief, allowed by "all tools").
- Holdout leakage check: none. Scanned all three E `session.jsonl` files (and envelopes) for the 12 holdout test
  names, the fixture's holdout test names and each assert line of V's private file: 0 hits. The word "holdout"
  appears only in skill text and E's own sentences about `0 tests`.
- Tokens: no `WB_TOKEN` value in any transcript or envelope (own or other roles' or watch tokens): 0 leaks.
  `WB_TOKEN` appears only as the skill's text. Transcript/envelope scan only (`leak_check`). The real wakes
  did NOT record the environment they were given (`env.json` exists only for the fake nanopi), so per-role env
  separation for the real run is by construction (`scrubbed()`, covered by the fake-nanopi test), not observed.
- Usage (sum over wakes; `input_tokens` includes cache reads):

| role | wakes | model calls | input | cache read | cache write | output |
|---|---|---|---|---|---|---|
| V | 4 | 18 | 397,439 | 313,353 | 84,042 | 6,751 |
| E | 3 | 21 | 471,667 | 452,657 | 18,962 | 7,545 |

- Wall time per wake: V 40.3 / 13.8 / 22.6 / 17.2 s; E 36.4 / 40.2 / 33.3 s.
- wb usage: V `next` 2 + `submit` 1 + `ack` 1 per wake; E `next` 2 + `submit` 1 + `ack` 1 (+ `say` 1 in wake-04
  and wake-06).
- E checkouts were in `/tmp/wb-<id>`, not in the persistent `ws-E` dir (`ws-E` stayed empty). V wrote to `/tmp/v1`
  (`wb checkout` went to `/tmp/wb-v-1`), not `ws-V`.

## Interpretation (not measured)

- E did not delegate. The round needed no sub-agent, and E never reached for `agent`.
- Fail→retry did happen (two verdict_fails), but the retries were not informed by the real failure. E diagnosed
  from its own local runs and chat ("tests/tests is nested; test_cmd finds 0 tests"), and in attempt 2 resubmitted
  the identical patch. Attempt 3 changed the code, but the suites still ran 0 tests, so the round never checked
  the candidate against the spec.
- V did write and freeze acceptance, but the layout was wrong. V's private tests were never executed, so this round
  shows no holdout pass or fail. The round exercised the routing, env, and leak paths; it did not measure
  candidate quality.
- The layout defect is in the instructions and the server, not in V's judgement: the skill says "unittest test_*.py
  files" with no path convention, and the fixture stores bare names. A fix would be: the skill states keys are bare
  file names (`test_public.py`), and the runner (or the server, on freeze) rejects acceptance where discover finds
  0 tests. Neither was changed here (the brief said not to add instructions).
- Holdout protection held for this round: E saw only public output and counts; no holdout name or content appeared
  in any E transcript.
- Cost: token counts only. No USD figure is computed here (no pricing data used). E's input (472k) exceeds V's
  (397k) mostly because E's wakes re-read more context per call.

## Not covered

- No candidate was judged against the real holdout (0 tests ran).
- Single sample, single run, one fixture.
