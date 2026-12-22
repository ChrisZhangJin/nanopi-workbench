# nanopi pull run 01 (real nanopi as E via skill + `wb`)

## Command and exit codes

- `python3 -B nanopi_pull.py --nanopi-bin /home/chris/bin/nanopi --root /tmp/nanopi-pull-01` → exit **0**. One real run, no retry.
- Wake command: `nanopi -p --output json --max-turns 15 --token-budget 300000 --no-hooks -C -S --skill skill/workbench --session-file /tmp/nanopi-pull-01/wake-01/session.jsonl`, prompt on stdin: `Check your workbench inbox and handle any work items.`, cwd = wake dir, timeout 600 s.
- Env: inherited `NANOPI_*` scrubbed except `NANOPI_PROFILE`; `WB_ADMIN_TOKEN` dropped; `WB_URL` + E's `WB_TOKEN` added; `/tmp/nanopi-pull-01/bin/wb` (symlink to `./wb`) prepended to `PATH`.
- nanopi exit 0, envelope `status=completed`, `finish_reason=stop`, 13.8 s wall.

## Timeline (ledger)

task_submitted(human) → chat(human) → acceptance_frozen(V) → **candidate_ready(E, attempt 1: add 40+2)** → evidence_ready(runner, 42, exit 0) → awaiting_decision(V, verdict pass).
Terminal `awaiting_decision`, candidates 1/2. The harness pre-check saw E's inbox 1 item before the wake and 0 after; only **1 of the 4 allowed wakes** was used.

## Transcript (wake-01/session.jsonl, 07:36:42–07:36:56 UTC)

1. `read` skill/workbench/SKILL.md
2. `bash`: `wb whoami; wb inbox` → role E, item 2 `acceptance_frozen`
3. `bash`: `wb show 2 --timeline` → **error** (`show` takes no id; usage message)
4. `bash`: `wb show -h; wb show --timeline` → timeline (E-redacted)
5. `bash`: `wb submit candidate_ready --json '{"attempt":1,"candidate":{"operation":"add","a":40,"b":2}}' --key item-2 && wb ack 2 && wb inbox` → ok, ack ok, items []
6. Final assistant message: summary of the handled item.

## Usage

Model `anthropic/claude-opus-5-5` (account `@cli`). input_tokens 112570 (cache_read 93023, cache_write 19533), output_tokens 581. 5 tool calls (4 bash, 1 read). No cost reported.

## Facts

- nanopi itself ran `wb inbox` (2×), `wb submit` (1×), `wb ack` (1×), plus `whoami` and `show`. The harness submitted nothing for E and never parsed nanopi output; it only read the envelope/transcript afterwards.
- E's token string appears in neither `session.jsonl` nor `envelope.json`; no `env`/`echo $WB_TOKEN` calls. Only skill text mentions `WB_TOKEN`.
- No `"expected"` value in the transcript: the V-private acceptance stayed hidden from E.
- 0 `agent` (sub-agent) calls; no delegation attempted.
- Used the key convention from the skill (`item-2`) and acked only after a successful submit.
- stderr: mcp `fslog` skipped (cleartext http), WASM extensions ignored, stats-store schema debug lines. Harmless.

## Interpretation

- The pull loop works with a real agent: skill + `wb` + two env vars were sufficient, with no adapter.
- The run passed on attempt 1, so the `verdict_fail` → second E wake path was not exercised with the real model; it is covered by the fake-nanopi test (2 wakes, fail → pass).
- The `wb show 2` slip suggests the skill's "for each item: `wb show`" reads like it takes an item id. Small skill/CLI fix (accept an optional id, or say "no arguments") would save one turn. Not changed in this run.
- ~112k input tokens for one item is mostly system prompt + skill re-sent per turn (83% cache hits).
