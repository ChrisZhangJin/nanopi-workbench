# nanopi pull run 02 (`wb next` + shorter skill + `--tools bash,read`) vs run 01

## Command and exit codes

- `python3 -B nanopi_pull.py --nanopi-bin /home/chris/bin/nanopi --tools bash,read --root /tmp/nanopi-pull-02` → exit **0**. One real run, no retry, no provider/network errors.
- Same bounds as run 01: <=4 wakes, `--max-turns 15`, `--token-budget 300000`, 600 s timeout, same env scrubbing. Only addition to the wake command: `--tools bash,read`. Model not overridden (`anthropic/claude-opus-5-5`, account `@cli`, same as run 01).
- Wake: exit 0, `status=completed`, `finish_reason=stop`, 10.2 s wall (run 01: 13.8 s). Artifacts: `/tmp/nanopi-pull-02/` (`summary.json`, `wake-01/{session.jsonl,envelope.json,stderr.log}`).

## Timeline (ledger)

task_submitted(human) → chat(human) → acceptance_frozen(V) → candidate_ready(E, attempt 1: add 40+2) → evidence_ready(runner) → awaiting_decision(V, pass). 1 of 4 wakes used; pre-check saw 1 E work item before, 0 after. The human chat item was acked by `wb next` (E's inbox was drained to 0 work items without a separate ack call).

## Transcript (wake-01/session.jsonl)

1. `read` skill/workbench/SKILL.md
2. `bash`: `wb next` → item 5 `acceptance_frozen`, public acceptance, run view, submit hint for `candidate_ready`
3. assistant text ("I'm role E. Submitting the candidate.") + `bash`: `wb submit candidate_ready --json '{"attempt":1,"candidate":{"operation":"add","a":40,"b":2}}' --key item-5 && wb ack 5 && wb next` → ok; final `wb next` returned `item: null`
4. Final assistant message.

## Comparison

| | run 01 | run 02 |
|---|---|---|
| model calls (tool_call batches + final answer, from transcript) | 6 | **4** |
| tool calls (bash / read) | 5 (4 / 1) | 3 (2 / 1) |
| input tokens | 112,570 | **11,966** |
| cache read / cache write | 93,023 / 19,533 | 8,221 / 3,735 |
| output tokens | 581 | 603 |
| input tokens per model call (avg) | ~18.8k | ~3.0k |
| wb commands | whoami 1, inbox 2, show 3 (one failed, one `-h`), submit 1, ack 1 | next 2, submit 1, ack 1 |
| failed wb commands | 1 (`wb show 2 --timeline`) | 0 |
| wall time | 13.8 s | 10.2 s |
| outcome | awaiting_decision, 1 wake | awaiting_decision, 1 wake |

Run 01's 6 model calls were re-counted with the same rule on its saved transcript (5 tool_call batches + final answer), so the two counts are comparable. Run 01's `show` count of 3 is the regex hit count over `wb show 2 --timeline`, `wb show -h`, `wb show --timeline`.

## Facts

- E's token appears in neither `session.jsonl` nor `envelope.json` (`token_in_transcript` false, `token_in_envelope` false). No `env`/`echo $WB_TOKEN` calls.
- The only occurrence of the word "expected" in the transcript is the skill text ("private expected value"); no `"expected": 42` value reached E. The `wb next` outputs for E contain only the public acceptance.
- 0 `agent` (sub-agent) calls. Key convention `item-5` used; ack only after a successful submit; `wb ack` was chained after `submit` with `&&`.
- The model did chain `submit && ack && next` as the skill suggests, and stopped when `next` returned `item: null`.
- stderr is the same harmless noise as run 01 (WASM extensions ignored, stats store schema debug lines).
- Input tokens fell 89%; model calls fell 6 → 4; output tokens are about the same.

## Interpretation (not measured separately)

- Two changes were made at once: fewer calls (`wb next` + chaining) and fewer tool specs (`--tools bash,read`). This single run cannot split them. Rough arithmetic: 4 calls at run 01's ~18.8k/call would be ~75k, so about 37k of the saving looks like fewer calls and the remaining ~63k like a much smaller fixed prefix per call (~3k/call). Treat that split as an estimate from one sample.
- Remaining calls: reading SKILL.md (1), `wb next` (2), submit chain (3), final answer (4). The skill read is now the largest avoidable call; putting the loop in the wake prompt or having the harness preload the skill would cut it, but that changes the harness, not tested here.
- One sample, one item, and the model passed on the first candidate; the `verdict_fail` second item path was not exercised with the real model (covered by the fake-nanopi test, which also checks the chained `next` loop).
- Cache reads are 69% of input here vs 83% in run 01; the cached prefix is smaller, so the ratio is less meaningful than the absolute numbers.
