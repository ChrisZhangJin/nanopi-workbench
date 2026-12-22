# nanopi E run 01

## Command and exit codes

- `python3 -B demo.py --executor nanopi --nanopi-bin /home/chris/bin/nanopi` → exit **0** (no retry needed).
- Adapter per attempt: `nanopi -p --output json --max-turns 12 --token-budget 300000 --no-hooks -C -S --session-file <attempt>/session.jsonl --append-system-prompt <text>`, prompt on stdin, env scrubbed of `NANOPI_*` except `NANOPI_PROFILE`, 900 s timeout.
- nanopi itself exited 0 (adapter did not record a non-zero code; `stderr.log` written).

## Timeline

| Time (UTC) | Event |
|---|---|
| 10:35:11 | nanopi session starts, user prompt written |
| 10:35:15 | assistant reply `{"operation": "add", "a": 40, "b": 2}` (duration_ms 4197) |
| — | adapter validates envelope `status=completed`, posts `candidate_ready` (attempt 1) |
| — | runner: `evidence_ready` result 42, exit 0; V: `verdict` pass |

Terminal state: `awaiting_decision`, candidates 1 of 2, verdict `pass`.
Ledger events: task_submitted → chat → acceptance_frozen → candidate_ready → evidence_ready → awaiting_decision.

## Artifacts

- Run temp root: `/tmp/dual-flywheel-9ciue71u/` (ledger `ledger.sqlite`, not deleted).
- Attempt dir: `/tmp/dual-flywheel-9ciue71u/nanopi-attempts/c0ba5c724a16/attempt-01/`
  - `prompt.txt`, `session.jsonl` (3 lines), `envelope.json`, `stderr.log`
- Scripted demo output (earlier, for reference): `/tmp/nanopi-poc-scripted.out`; real demo output: `/tmp/nanopi-real.out`.

## Usage

- Model reported in envelope: `anthropic/claude-opus-5-5` (account `@cli`, base_url `http://${LLM_GATEWAY_HOST}`).
- input_tokens 17496 (cache_write 17492, cache_read 0), output_tokens 22. No cost figure reported.
- Usage store note from stderr: `stats store schema v4 is newer than this nanopi (v3)` (harmless debug line).

## Observations

Facts:
- nanopi made **no tool calls** in the session: 0 `agent` calls, 0 subagents, 0 archives under `.nanopi/agents` for this attempt.
- The session has exactly 2 messages (user prompt, assistant JSON). There was no reporting turn to evaluate.
- The envelope carries no tool list, so the `agent` tool's availability is not directly observed.
- The model that ran was opus-5-5 from nanopi's default config, not the `claude-haiku-5-5` named in the brief.
- Startup stderr: mcp server `fslog` skipped (cleartext http to remote host); WASM extensions ignored.

Interpretation:
- The `agent` tool was most likely available: in source, print mode enters agent mode only with `NANOPI_AGENT_ID` or `--brief`, and the adapter scrubs both. This is inferred, not confirmed from a transcript.
- The task was a one-line arithmetic answer, so not delegating is the expected behaviour. This run gives no evidence about whether a post-report turn is sufficient. A harder task would be needed to test that.
- The workflow passed on the first candidate, so the real run did not exercise the fail-then-pass retry path. Retry prompts and the no-post behaviour for malformed/failed output are covered only by the fake-executable tests.
- The `.nanopi/agents/.../a6/` files modified during the run are this dispatched agent's own brief/transcript files, not nanopi child archives for the E attempt.
