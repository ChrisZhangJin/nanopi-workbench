# Dual-flywheel localhost POC (pull-inbox)

Python 3.12 stdlib only; no model credentials, no third-party packages. The workbench itself starts containers only for the code-task runner (`python:3.11-slim`, already local, never pulled). The server binds to loopback unless you give it another host.

Agents are clients that **pull**. The workbench never launches or pushes to agents. Each run has one token per role (E, V, runner, human) carrying scopes; the server derives the role from the token. Each role has an inbox: an accepted transition writes the next role's item in the same SQLite commit. Items are redelivered until acked. See [docs/design/pull-inbox-poc.md](docs/design/pull-inbox-poc.md) for the full design and deferred items.

## Run the demo

```sh
python3 -B demo.py                          # exit 0 when fail -> pass ends in awaiting_decision
python3 -B -m unittest -v test_workbench.py
```

`demo.py` starts `workbench.py` on `127.0.0.1` with an ephemeral port and a temp SQLite file (printed as `database`). It creates a run with the admin token, posts one human chat, then polls V, E, and the runner through `./wb` as client subprocesses until the inbox is drained. The demo prints and asserts `fail -> pass`; nothing is adopted or merged.

## Start a server, create a run, get tokens

```sh
export WB_ADMIN_TOKEN="$(python3 -c 'import secrets;print(secrets.token_hex(16))')"
python3 workbench.py /tmp/wb.sqlite 8765 &        # prints the port; here 8765
curl -s -X POST http://127.0.0.1:8765/runs -H "Authorization: Bearer $WB_ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -d '{"task":"add two fixed numbers","max_candidates":2}'
```

The response contains `run_id` and `tokens` (`E`, `V`, `runner`, `human`). Give each agent only its own token:

```sh
export WB_URL=http://127.0.0.1:8765 WB_TOKEN=<tokens.V>
./wb whoami./wb next                  # one call: first unacked work item + event + run + allowed submit targets + pending chat (acked); work is never acked
./wb inbox                 # work items + chat items (info: true); "work" counts work only
./wb inbox --work          # work items only (used by pre-checks)
./wb show 1                # one of your own inbox items with its role-filtered event (404 otherwise)
./wb show --timeline
./wb ack 1
./wb submit acceptance_frozen --json '{"public":{...},"private":{...}}' --key item-1
./wb say "status update" --key s1
```

`WB_ADMIN_TOKEN` is only needed to create runs. Never print or commit tokens.

## Code tasks (kind `code`)

```sh
python3 -B demo_code.py      # exit 0: patch_bad fails the holdout, patch_good passes, awaiting_decision
curl -s -X POST http://127.0.0.1:8765/runs -H "Authorization: Bearer $WB_ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -d '{"kind":"code","fixture":"textstats","max_candidates":3}'
```

The server loads `fixtures/<fixture>/repo/` (file map, 256 KiB cap, sha256 over canonical JSON), `TASK.md` (becomes `run.task`) and `fixture.json` (`allowed_paths`, `test_cmd`). The run view gains `kind` and `code` (`fixture`, `base_sha256`, `files`, `allowed_paths`, `test_cmd`, `patch_cap`); `GET /repo` (`wb repo`) returns the snapshot.

Flow (same `RULES` and inbox routing as the toy run):

1. V freezes `{"public":{"files":{...}},"private":{"files":{...}},"pass_rule":"all suites pass"}`. Keys are **bare file names** `test_[A-Za-z0-9_]+.py` with no directory part (`tests/` is added automatically by `wb checkout` and the runner; `tests/test_x.py` is refused with 400). Public and private names must differ. On freeze the server dry-collects both suites on the base repo in the runner's container settings (collect only, nothing runs) and refuses a suite that imports badly or collects 0 tests (400). Without docker it falls back to an ast check (`discovery: static`). The counts are recorded: V sees both, E sees the public count and the holdout count only. The server adds sha256 per half and a public holdout summary `{files:N, sha256, collected}` (no names); E never sees private names or content.
2. E: `wb checkout DIR` (base repo + public tests under `tests/`, `git init` + one commit; refused before acceptance is frozen), edit, run `test_cmd` locally, `wb submit-patch DIR --key K [--attempt N]` (stages all changes incl. new files, `git diff` vs the base commit, posts `{attempt, patch, sha256, base_sha256}`).
3. Server rejects patches over 128 KiB, binary diffs, symlink/submodule modes, absolute or `..` paths, `.git`, any test path (`tests/`, `test_*.py`, `*_test.py`, `conftest.py`), paths outside `allowed_paths`, wrong `sha256`/`base_sha256`/`attempt`, and anything `git apply --check` refuses on a temp copy.
4. The runner (`worker.py runner` -> `runner_code.py`) re-validates, applies the patch in a temp copy and runs each suite in its own container (below); it posts `evidence_ready` `{status: ok|inconclusive|patch_rejected, candidate_sha256, attempt, base_sha256, acceptance_sha256, runner_version, isolation, suites:{public, holdout}}`, each suite `{status, exit_code, run, failures, errors, skipped, duration_s, timed_out, output_sha256, output_bytes, output_tail}`. Once the suites have run, it also adds `full_tests` (below).
5. V applies the pass rule (status ok, every suite exit 0 and run > 0) -> `verdict` `{verdict, reasons}`; any suite with 0 tests makes the evidence `inconclusive` with `reason: no tests ran`, whatever the exit code. Fail under the cap goes back to E; pass or cap -> `awaiting_decision`.
6. Identical candidates are refused: a `candidate_ready` whose patch sha256 equals an earlier candidate of the run gets 409 `duplicate candidate: identical to attempt N; change the patch before resubmitting`. It does not use the cap and stores no idempotency result (a replay of the same key and body still returns the original result).

**Optional Lark handoff alert:** Set `WB_LARK_WEBHOOK_URL` to a Lark/Feishu custom bot HTTPS webhook on `open.larksuite.com` or `open.feishu.cn` before starting the server. It is off by default. Optionally set `WB_DASHBOARD_BASE_URL` to the tokenless dashboard origin; recipients must authenticate separately. Only terminal events committed while enabled are queued; existing history is not backfilled. A background outbox retries failures up to five times. A crash or uncertain network response after delivery can cause duplicates; exactly-once delivery is not guaranteed. Alerts contain only run ID, verdict, handoff reason, attempt and optional link, not test details. No approval or merge is performed.

**Human decision relayed by V (opt-in).** `POST /runs` with `"human_gate":"v_relay"` (code runs; `resident_setup.py` sets it). This deliberately replaces the earlier "no agent token may adopt" rule for such runs: **the server cannot verify the human**, so each record carries `relayed_by: "V"`, `human_verified: false` and a label. When the run reaches `awaiting_decision` (pass, or cap used up), V gets a work item; it shows the human a Chinese summary in its TUI, waits, then submits `human_decision` `{decision: adopt|reject, reason, human_reply, candidate_sha256}`. `adopt` needs a last verdict of `pass` and ends in `adopted` (nothing is applied or merged). `reject` needs a reason: under the cap the state is `decision_rejected` and E retries with that reason (the verbatim reply is not forwarded to E); otherwise `rejected`. The decision item cannot be acked without a decision; restarting V's session presents it again. Scripted clients never answer it.

**Public plan summaries:** V may include `"plan":{"strategy":"...","criteria":"..."}` in acceptance, and E may pass `--approach "..."` to `wb submit-patch`. Each nonempty field is limited to 2048 UTF-8 bytes. These are intentional public summaries, not private tests or reasoning; the pass rule remains unchanged. In workflow runs the server refuses (400, `holdout_refused`) an acceptance whose `plan.strategy` or `plan.criteria`, or a verdict whose `summary`, copies a holdout name, code line or hash; it catches copies, not paraphrases, and does not check the public test bodies.

What E sees (timeline, `/next`, `wb show ID`): `evidence_ready` = `{status, reason?, candidate_sha256, attempt, isolation, suites:{public:{...full public fields...}, holdout:{passed, run, failed}}}`. On `verdict_fail` E gets the public-safe feedback `for_e` = `{evidence_seq, status, reason, candidate_sha256, attempt, suites:{public:{exit_code, run, failures, errors, output_tail}, holdout:{passed, run, failed}}}`; V's free-text `reasons` and any holdout name, output or hash are never forwarded. V, runner and human see everything.

### Git-source fixtures and per-fixture limits

Instead of `repo/`, `fixture.json` may name a local git repo as the base:

```json
{"source": {"git": "/path/to/repo", "ref": "HEAD"}, "allowed_paths": ["workbench/"],
 "limits": {"snapshot_bytes": 2097152, "timeout_s": 600, "memory_mb": 512, "tmpfs_mb": 64},
 "image": "wb-runner-git:local", "python_path": ["workbench"], "test_cmd": "..."}
```

- The snapshot is the tracked text files of `ref` (default `HEAD`) at run creation; uncommitted changes are not included. Binaries (NUL byte or not UTF-8), symlinks and submodules are skipped and listed in `run.code.skipped`; the commit hash is `run.code.commit`. Executable bits survive `wb checkout`, patch apply and the runner. The source repo is only read (`rev-parse`, `ls-tree`, `cat-file`). A tracked top-level `tests/` is refused (acceptance tests go there). The 200-file limit still applies, as does 128 KiB per patch and 256 KiB for acceptance files.
- Limits (default / hard maximum): `snapshot_bytes` 256 KiB / 8 MiB, `timeout_s` 60 / 600 (per suite), `memory_mb` 256 / 2048, `tmpfs_mb` 16 / 512. tmpfs pages count against the memory limit. Freeze-time discovery keeps its 45 s total budget; each suite that succeeds is kept in process memory, so a retry with the same key after a timeout collects only the remaining suites. They come only from the admin-owned `fixture.json`, are fixed in the run at creation and are never read from agent payloads.
- `image` is one of `python:3.11-slim` (default) and `wb-runner-git:local`. `python_path` lists snapshot directories for `PYTHONPATH` in the container (default `["."]`).
- Build the git image once on the host (nothing pulls or builds it automatically): `docker build -t wb-runner-git:local runner_image`; where `deb.debian.org` is slow add `--build-arg DEBIAN_MIRROR=http://mirrors.aliyun.com` (apt signatures are still checked).
- `/tmp` stays `noexec` for every fixture: tests can create git repos there and run `git` or `python script.py`, but cannot execute a file placed in `/tmp` directly (this includes git hooks there). Tests that need docker cannot run in the sandbox (this repository's are listed in [runner-tests](docs/guides/runner-tests.md)).
- `fixtures/nanopi-workbench/` uses this; its `TASK.md` is a placeholder, and `wb-start.sh` refuses to start while it contains `WB-TASK-PLACEHOLDER`.

### Runner isolation

`docker run --rm --init --pull never --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --cpus 4 --memory 256m --memory-swap 256m --pids-limit 64 --ulimit nofile=256:256 -v <repo>:/work/repo:ro -v <tests>:/work/tests:ro python:3.11-slim python -m unittest discover -s /work/tests -t /work/tests`, one container per suite, 60 s host-side timeout (the client is killed, then the container is force-removed with `docker rm -f` within a 20 s cleanup limit; exit 124). Public and holdout tests are separate temp dirs; the evidence store is never mounted. If the daemon or the local image is unavailable the runner posts `status: inconclusive` and runs nothing; candidate code never runs on the host (patching is `git apply`, a file rewrite).

**Full tests (`full_tests`, `fulltests.py`).** After the suites, the runner runs the repository's own tests in two more containers with the same settings, once on the base and once on the candidate, each with its own time limit (60 s by default). It compares them test by test and adds the hashed result to the evidence; a run that gives no usable result makes it `complete: false` with the side and the cause. The server refuses an object whose hashes or comparison do not match (400). The comparison decides nothing: the pass rule, conditional adoption and human decisions ignore it. E never sees it. Only `congress_watch.py` judges it.

**Not isolated with the plain launch commands** (`run.sh`; for the printed `docker run` commands see [E and V in containers](#e-and-v-in-containers)): E, V, runner and the server are same-UID host processes (E's shell could read the SQLite DB, the fixture's holdout files on disk, or other roles' tokens if it finds them); the runner trusts the docker daemon (docker-group access is root-equivalent) and the image; agents share the host network and loopback server; the holdout `sha256` is public by design (commitment, not secrecy).

## Temp dir, leak check, stage timing (flywheel-v3)

- `wb tmpdir` prints `<temp root>/wb-<run_id>-<role>` (the temp root is `WB_TMP_ROOT`, else `/tmp`; `TMPDIR` is never used to derive it). The directory is created with mode 700, or an existing one is reused only if it is a real directory owned by you with mode 700. Run `export TMPDIR="$(wb tmpdir)"` before work; run it again after a round change.
- `wb leakcheck --private DIR --public DIR` scans the temp root for private names and code lines (exit 0 no leak and nothing unchecked, 1 leak, 2 unchecked items). Directory and symlink names are compared too (links are never followed); fifos, devices and unreadable files are listed as unchecked (exit 2); special files are never opened. A socket has no content to read, so it is not unchecked: its name is compared (a match is a leak), new sockets are listed under the report key `sockets` (always present), and sockets alone never change the exit code. It only examines the temp root; V must still check the plan, public bodies and verdict summary by hand. The matched text is never printed.
- `python3 -B workbench/mutation_check.py --manifest FILE [--jobs N]` runs the reference and each mutated variant of a manifest (`wb-mutations/1`) and prints one JSON object.
- `wb stage start NAME` / `wb stage end` record phases (NAME: 读代码、写测试、参考实现、写实现、跑测试、返工、泄漏检查、其他). `wb record timing` shows only your own role's phases.
- `python3 -B workbench/timing.py show --ledger LEDGER --run RUN [--json]` prints a run's timing read-only. It is run by the human, not by agents.

Launch lines printed by `resident_setup.py` (and written by `wb-start.sh`) set `TMPDIR`; the `run.sh` from `resident_loop.py` does not (see `docs/guides/resident-ev.md`).

## nanopi watch sidecar

A nanopi `[[watch]]` sidecar polls cheaply (no model tokens) and only nudges the session to run `wb next`. Give it a **watch token**, not the role token:

```toml
[[watch]]
name     = "workbench"
command  = "WB_TOKEN=$WB_WATCH_TOKEN wb inbox --watch"
interval = "30s"
notify   = "Workbench has {count} new work item(s); run `wb next`."
```

- `WB_TOKEN` is the normal role token (E's token for a nanopi E). It goes only into the model's environment, as `WB_URL` + `WB_TOKEN`.
- `WB_WATCH_TOKEN` is the per-run watch token from `POST /runs` (`watch_tokens.E`). It can only call `GET /inbox/summary`; every other endpoint returns 403, so even a misconfigured command cannot ack, consume, say or submit.
- `wb inbox --watch` prints one line: `{"count":N,"keys":["<id>",...]}` (work items only, chat excluded, keys as strings). It never acks and never prints a token.
- The sidecar never acks. Acking happens only in the session, after `wb submit`.
- Reruns: set `WB_ENV_FILE` to a mode-600 env file (e.g. `ROOT/env/E.env`) and use `command = "wb inbox --watch"`. `wb` then takes `WB_URL` and the token from the file only, so replacing the file switches to the new run. Keys become `<run>.<id>`, with `.rN` added after N * 30 minutes unacked (not for `awaiting_decision` / `wrapup_approval`), so a stalled item notifies again. An unreachable server prints `{"count":0,"keys":[]}` with exit 0; every other failure exits 1.

## Watch the run in a browser (read-only dashboard)

`POST /runs` also returns an `observer_token`: a per-run, read-only token for a human status page.
The page is served by the server itself at `GET /ui` and reads the run through JSON endpoints that
accept only an observer token (or the admin token, which sees every run):

```sh
# server already running on 8765 (as above)
open http://127.0.0.1:8765/ui          # then paste the observer_token into the page
```

- The token is entered in the page and kept in `sessionStorage` (per tab); it is sent as an
  `Authorization` header and never placed in the URL.
- The page polls every 4 s and shows: run state, a role card per E/V/runner (pending work/chat,
  last ack/submit, idle time; `⚠ stalled` when pending work sits longer than 10 min), the event
  timeline, candidates + evidence per attempt (holdout as pass/run/failed counts), verdicts, chat.
- Private/holdout content is redacted unless the request asks for it: only when the page's
  **reveal private** toggle (with warning banner) is on does the page add `?reveal=1`.
- The observer token is 403 on every POST, on `GET /next` (side effect) and on `/ack`; role tokens
  (E/V/runner/human) are 403 on the dashboard endpoints. Watch tokens stay 403 there too.
- `dashboard.html` is a single self-contained page (inline CSS/JS, no CDN). It is served with
  `Content-Security-Policy: default-src 'none'; ...` and `X-Content-Type-Options: nosniff`.

### Task list, state machine, shared area, rendered content

Four more read-only `GET` endpoints, derived from the ledger (no writes, no new tables). Admin token: every run;
observer token: its own run only (other ids: 404); role and watch tokens: 403.

| Route | `Ledger` method | Returns |
|---|---|---|
| `/ui/tasks` | `dashboard_tasks` | task summaries with ticket counts and `hidden_v_only` |
| `/ui/runs/<id>/board` | `dashboard_board` | `states`, `edges`, `transitions`, key `nodes`, `ring` (current step) |
| `/ui/runs/<id>/shared[?reveal=1]` | `dashboard_shared` | task record, experiments, tickets with history |
| `/ui/runs/<id>/content[?reveal=1]` | `dashboard_content` | `items`, each with its declared `format`, `text`, `sha256` |

`render.py` (stdlib only) does the parsing on the server, so the page only builds DOM nodes:

- `render_markdown(text)` -> `{"blocks": [...], "fallback": null | "too_large" | "error"}`. Block types: `heading`,
  `paragraph`, `list`, `table`, `code`, `quote`; inline types: `text`, `code`, `bold`, `link` (http/https only).
  Raw HTML stays plain text.
- `highlight(text, format)` -> one list of `[class, fragment]` pairs per line, for `json`, `python`, `diff`;
  everything else is `plain`.

What an observer sees: without `?reveal=1`, no more than `GET /ui/runs/<id>` and what E can read (`shared` tickets
as E reads them; `v_only` tickets only counted; no private acceptance files or V's reasons). With `reveal=1`, also the
private acceptance, the reasons and all tickets as V reads them. Holdout `output_tail` is never returned.

### Preview a candidate before merging

```sh
python3 -B workbench/preview_dashboard.py [--host H] [--port N]   # from the repository root
```

It serves only synthetic data (runs `awaiting`, `retry`, `adopted`) from a new ledger in the system temporary
directory; no docker, and the checkout may be read-only. The first stdout line is JSON: `url`, `admin_token`, and
`runs.<name>.{run_id, observer_token}`; these tokens work for this preview only. Defaults: `127.0.0.1`, a free port.
A non-loopback `--host` (including `0.0.0.0`) prints a warning, because tokens then cross the network in plain HTTP.
Stop with Ctrl-C or SIGTERM; the temporary directory is removed. The preview runs the checkout's code, so run
untrusted candidates in a container.

## Design rules (what the code enforces)

- Every read and write requires a Bearer token; unknown tokens get 401. Role comes from the token, never from the request.
- Scopes gate actions. `RULES` maps each transition to its legal source states, role, and scope. Without `human_gate`, no token can adopt and `awaiting_decision` is terminal; with it, V (and only V) may relay the human's decision (below).
- An accepted transition, its event, and the next role's inbox item are written in one SQLite commit. Rejected requests roll back and are not recorded under their idempotency key.
- Submissions (`/transition`, `/say`) require an idempotency `key`. The same key and body return the original result; the same key with a different body is rejected.
- `candidate_ready` beyond `max_candidates` is rejected; a `fail` after the last candidate ends in `awaiting_decision`.
- Acceptance is split: `public` is visible to all readers; `private` (the expected result) is visible only to V, runner, and human. E sees neither the private half nor its event payload.
- `say` (chat) writes a server-stamped timeline event and, in the same commit, an informational inbox item (`kind: chat`, `info: true`) for every other role of the run, never for the sender. Chat items are ackable but never change state and never count as work.
- `GET /next` (`wb next`) is the one-call wake: first unacked work item (`id`, `kind`, `key`), its event filtered like the timeline (E never sees the private acceptance), the run view, the caller's allowed `submit` targets with a payload hint, and the texts of pending chat items, which it acks in the same transaction. It never acks a work item; empty inbox returns `{"item": null, ...}`. `inbox`, `show`, `ack` are unchanged.
- Watch tokens (`watch_tokens` in the `POST /runs` response: one each for E, V, runner; none for human) carry only `read_inbox_summary`. `GET /inbox/summary` (`wb inbox --watch`) accepts them and the role token of the same role. Every other endpoint returns 403 to a watch token.
- Observer tokens (`observer_token` in the `POST /runs` response; one per run) carry `read_public` + `reveal_private` and are read-only: 403 on every POST, on `GET /next` (it acks chat) and on `/ack`. They power the dashboard endpoints `GET /ui/runs` and `GET /ui/runs/<id>?reveal=1`; private acceptance, holdout names/content and V's private verdict reasons are returned only when `reveal=1` is requested explicitly. Role tokens are refused on those endpoints; the admin token may list/read every run.
- `GET /inbox/<id>` (`wb show ID`) returns only the caller's own item (else 404, like ack) with its event, filtered like the timeline.
- The runner maps only the fixed `add` operation to code. Candidate data is never evaluated or executed.

## Real nanopi as E (pull only)

```sh
python3 -B nanopi_pull.py --nanopi-bin "$(command -v nanopi)"   # exit 0 when awaiting_decision is reached
```

`nanopi_pull.py` starts the server and scripted V/runner pull clients. Each round it does a read-only **pre-check** (`wb inbox --work` with E's token) and wakes `nanopi -p` only when E has work items (chat alone never wakes it), standing in for a client-side `/loop`. nanopi gets `--skill skill/workbench -S -C --no-hooks --max-turns 15 --token-budget 300000`, a 600 s timeout, `wb` on `PATH`, and only `WB_URL`/`WB_TOKEN` (inherited `NANOPI_*` agent-mode variables and `WB_ADMIN_TOKEN` are scrubbed). Optional `--tools LIST` and `--model NAME` are passed through to nanopi (default: not passed). The skill loop is `wb next` -> work -> `wb submit ... --key item-<id> && wb ack <id>` -> `wb next`. `summary.json` records model calls per wake (tool_call batches + final answer, counted from the transcript). Nothing parses nanopi output or submits for it. At most 4 wakes; each wake's `session.jsonl` and `envelope.json` are kept under the run dir, and `summary.json` records the timeline and transcript facts. `testdata/fake_nanopi` is a model-free stand-in used by the tests.

## Workflow runs

`"workflow"` on a `code` run is opt-in: `flywheel-v1` (the version used by the demos), `flywheel-v2` (same nodes and edges, one validated template per step under `workflow/contracts/v2/`) or `flywheel-v3` (v2 plus the post-adoption wrap-up below). `wb next` returns the template of your current step as `contract`; in a v2 or v3 run with `human_gate`, V in `awaiting_decision` also gets H's (human review) template. Without `workflow` the run is a plain run.

`wb-start.sh` (and `resident_setup.py --workflow auto`) picks the workflow in this order: `WB_WORKFLOW`, then `"workflow"` in the fixture's `fixture.json`, then `flywheel-v1`. A name not registered in `workbench.WORKFLOWS` is refused before anything starts. `fixtures/nanopi-workbench` selects `flywheel-v3`.

## Conditional adoption, human actions and audit

**Policy (opt-in, frozen at creation).** Only the admin token can set it: `POST /runs` with `"adopt_policy"` (`resident_setup.py --adopt-policy FILE`), for `kind: code`, `workflow: flywheel-v2` or `flywheel-v3`, `human_gate: v_relay` runs:

```json
{"mode": "conditional", "allow": ["workbench/README.md", "workbench/docs/"],
 "regression": ["workbench/test_dashboard.py"], "manual_checks": []}
```

`allow` holds file paths or `dir/` prefixes and may not cover protected paths (server, runner, page, tests, `workflow/`, fixtures and the like; `PROTECTED_PATHS`). The runner also runs the `regression` suite. When V's verdict would reach `awaiting_decision`, the server checks the evidence, open severe tickets, the patch's paths and change types, manual checks and earlier human actions itself. Only if every check passes does it record `adopted` (actor `policy`, no human reply); otherwise the human decides, exactly as without a policy. Without a policy nothing is ever adopted automatically. Adoption is only a ledger record: nothing is applied, merged, committed or pushed.

**Human actions** (V relays them with `wb submit human_decision`, always with the human's own words in `human_reply` and the current `candidate_sha256`):

- `defer` (needs `reason`) parks the decision in `decision_deferred`, with no deadline; `resume` brings it back. A deferred run can be rejected but not adopted.
- `supplement` with `mode: "rerun"` has the runner rerun the same candidate against the frozen acceptance (`supplement_running`, `supplement_evidence`; at most 3 per candidate). While it runs, or if the latest rerun did not pass (every suite ok, exit 0, no failures, errors or timeout, and the frozen test count run; skipped tests alone do not fail it), adoption is refused.
- `supplement` with `mode: "note"` (needs `reason`) records a manual check result; it is not test evidence.

History is append-only, and none of these actions changes the candidate count or the original verdict.

**Audit (read-only).** `GET /ui/runs/<id>/audit[?reveal=1]` (admin, or this run's observer) returns the frozen `policy`, its `evaluation` (`adopted` or `manual`) and the decision `actions`, each with `decided_by` `policy`, `human_relayed` or `runner`. Failed check codes and free text (`reason`, `human_reply`, `mode`) appear only with `reveal=1`; E sees none of them anywhere. The dashboard shows it under 轮次记录 as 采纳审计.

## Monitored delegation (`wb-delegation/1`)

Off by default. An agent (the delegate) may decide on a candidate or a next-task draft in your place. A decision takes effect only after two senators, `nanopi -p` calls with different models, have reviewed it: nobody opposes and at least one approves. Your own decision in V's TUI always works and ends a review in progress.

**Enable:** `WB_DELEGATION=/path/table.json ./wb-start.sh <task>`, or `resident_setup.py --delegation FILE` (default `$WB_DELEGATION`; `""` = off). The next round is delegated only if `WB_DELEGATION` is set where its start script runs. The table:

```json
{"format": "wb-delegation/1", "matters": {
  "candidate_adopt": {"level": "monitored", "timeout_s": 600, "expires": "2027-01-31T00:00:00+08:00",
    "senators": [{"name": "s1", "model": "acct/model-a"}, {"name": "s2", "model": "acct/model-b"}]},
  "draft_approve": {"level": "off"}}}
```

The matters are `candidate_adopt`, `candidate_reject`, `draft_approve` and `draft_reject`; a missing one is `off`. A `monitored` one needs all four keys, at least two different models (the text after the last `/` counts), `timeout_s` 1 to 3600 and a time zone in `expires`. An unknown key makes the table invalid; a `full` entry stops all delegated decisions.

Setup writes `<root>/env/delegate.env` and `senator.env` (mode 600) and starts `senate.py`. You or your coordinator start the delegate; it uses `wb delegate show | decide | audit` with `WB_ENV_FILE=<root>/env/delegate.env`.

- **Cost:** each senator call is a paid model call: at least two per submitted decision, more with retries.
- **Revoke:** set `level` to `off` or delete the table; no restart. A review in progress ends as `revoked`; decisions in effect stay.
- **Log:** `python3 -B workbench/delegation.py audit --ledger <root>/ledger.sqlite --run <run_id>` on the host, without a token, or the dashboard (轮次记录, 采纳审计).
- **`senate.py` is not restarted** when it ends; the review waits until you start it again with `<root>/env/senator.env` ([how](docs/guides/resident-ev.md#9-monitored-delegation)) or decide yourself.
- **After a delegate's decision** `resident_loop.py` merges and starts nothing and prints `delegate_decided`, unless you run it with `--allow-delegate` (off by default), which lets the delegate's adoption or approval count like yours; else run `handoff_round.py` or `land.py` yourself.
- **Same system user:** the API permissions do not stop a process of the same system user, including a delegate on the host, from editing the table or the ledger. Isolate it in a container or under another system user.
- **Deferred:** full delegation (requesting draft changes, defer/resume; the delegate itself neither merges nor starts); other matters that bills reserve for the user; a trial with real-model senators (yours to do on the host after landing); candidate code that alters the test framework or reads the recorder's keys inside the test process can still forge the full-tests comparison ([forged results](docs/guides/runner-tests.md#forged-results)).
- **User only, no interface for the delegate:** the constitution, signing bills, pushing, deleting data, changing the table.

## Experience hand-off between runs

Each run has its own ledger, so lessons and open issues are carried over by hand, with the human in control. Without an import a run behaves as before, and approval rules never change.

1. **Retrospective (optional).** When a run has ended (`adopted`, `rejected`, or `awaiting_decision` without `human_gate`), V records it once: `wb retro --json '{"lessons":[{"kind":"test_gap","attempt":1,"text":"..."}]}' --key retro`.
2. **Export** (human, on the host; the ledger is opened read-only):

   ```sh
   python3 -B workbench/handoff.py export --source <root>/ledger.sqlite:<run_id> [--source ...] [--exclude ID ...] --out bundle.json
   ```

   The mode-600 bundle holds only lessons (this run's and the ones it imported) and open `shared` tickets; `v_only` tickets, ticket notes, task text, plans, patches, test output, verdict reasons, human replies, policies and tokens are never exported. Holdout copies (in lessons and non-E tickets) or a token fail the whole export (`export_unsafe`). Limits: 20 lessons, 20 issues, 32768 bytes; choose with `--exclude`, nothing is truncated.
3. **Review.** Read `bundle.json`; delete or edit entries as you like, then take the hash of the file you approve: `sha256sum bundle.json`.
4. **Import** into a new `flywheel-v2` or `flywheel-v3` code run. Giving the hash is the confirmation:

   ```sh
   resident_setup.py ... --workflow flywheel-v2 --import-experience bundle.json --import-sha256 <hex>
   WB_WORKFLOW=flywheel-v2 WB_EXPERIENCE=bundle.json WB_EXPERIENCE_SHA256=<hex> ./wb-start.sh <task>
   ```

   (`WB_WORKFLOW` is not needed when the fixture already selects `flywheel-v2` or `flywheel-v3`.) Issues become new open `shared` tickets with `origin`; E reads the lessons with `wb record experience` and must send `--experience-sha256` with each `submit-plan`.

### Draft the next task from a bundle

`nexttask.py` turns chosen bundle entries into a task draft in which the goal, every requirement and every acceptance case names its sources. It is offline: it reads only the files named on the command line, calls no model and opens no ledger.

```sh
# human: choose 1-10 entries of the reviewed bundle; L:<id> is a lesson, I:<source_run>/<id> an issue
python3 -B workbench/nexttask.py select --bundle bundle.json --bundle-sha256 <hex> --item L:<id> [--item ...] --out selection.json
# V, asked by the human in its TUI: write proposal.json, then check and render it
python3 -B workbench/nexttask.py render --selection selection.json --proposal proposal.json --out draft.md
# human: approve the reviewed draft by its hash
python3 -B workbench/nexttask.py export --bundle bundle.json --bundle-sha256 <hex> --selection selection.json --proposal proposal.json --draft draft.md --approve-sha256 <hex> --out TASK.next.md
```

1. **Select**, then give V the path of `selection.json`. V writes the proposal, runs `render` and reports the draft's path, its hash and where the evidence is thin.
2. **Review** `draft.md`. The tool checks structure and that cited sources exist, not whether the content is right. Confirm that each requirement follows from its sources, that the acceptance cases are concrete and can fail, that the goal is worth doing and small enough, that the reasons under 未采用的来源 hold, and that nothing restates private or holdout tests or loosens approval, isolation or permissions.
3. **To change something**, edit the proposal and render to a new file; never edit the Markdown (`export` refuses it with `draft_mismatch`).
4. **Export** with the hash of the draft you approve (`sha256sum draft.md`). It repeats every check and writes a byte-identical copy. The hash records which bytes were confirmed, not who confirmed them.
5. Whether `TASK.next.md` becomes a `TASK.md` is up to you: the tool never writes `TASK.md` or below a `fixtures` directory, commits nothing and starts nothing.

Outputs are new mode-600 files; an existing path is refused. A failure exits 1, leaves no output, and stderr starts with an error code.

## Post-adoption wrap-up (`flywheel-v3`)

When a `flywheel-v3` run reaches `adopted` (by the human or by policy), V gets a work item and, without being asked, closes and opens tickets, records the lessons (`wb wrapup record`) and submits the next-task proposal (`wb wrapup propose`). The server renders the draft and builds the bundle. The human reads the draft and answers in V's TUI with approve, reject or revise (which may state a new goal); V relays the answer (`wb wrapup decide`, recorded as unverified). On approval the server automatically writes the approved `TASK.next.md` and `bundle.json` to `<root>/next-task`, beside the ledger (directory mode 700, files 600), and the reply carries `export_path`. It never overwrites anything that already exists there; a failed export (`export_error`, starting with an error code) does not undo the approval, and `wrapup.py export` below is the manual fallback. Nothing is written to `TASK.md`, merged or started. The states are `record` → `draft` → `awaiting_approval` → `approved` or `rejected` (`revise` returns to `draft`).

The human reads and exports on the host (V hands over these commands with absolute paths and never runs them; the ledger is opened read-only):

```sh
python3 -B workbench/wrapup.py show --ledger <root>/ledger.sqlite --run <run_id>              # status, hashes, draft, bundle
python3 -B workbench/wrapup.py export --ledger <root>/ledger.sqlite --run <run_id> --out DIR  # approved only
```

`export` creates the new directory `DIR` (mode 700) with `TASK.next.md` and `bundle.json` (mode 600), the approved bytes; `bundle.json` can be imported into the next run as above. A failure exits 1 and stderr starts with an error code.

While a wrap-up is unfinished, `resident_setup.py --stop ROOT` and `./wb-start.sh stop <task>` refuse with `wrapup_pending: <status>` and signal nothing. Add `--force` to stop anyway.

## Landing an adopted patch (`land.py`)

Adoption is only a ledger record. On the host, the human can land the adopted patch as one local commit on the repository's current branch, and revert it:

```sh
python3 -B workbench/land.py apply --ledger <root>/ledger.sqlite --run <run_id> --repo DIR --candidate <sha256> --test-cmd 'CMD' [--timeout SECONDS]
python3 -B workbench/land.py rollback --repo DIR --run <run_id>
```

`apply` reads the ledger read-only and requires the run to be `adopted`, and `--candidate` to equal both the adopted sha256 and the sha256 of the patch text. `DIR` must be the top level of a work tree, on a branch, with HEAD at the run's base commit and nothing uncommitted or untracked (ignored files are allowed; `assume-unchanged` and `skip-worktree` entries are not). The patch is applied in a temporary clone, where the files git changed must equal those `validate_patch` lists. `CMD` is split with `shlex` (no shell) and run at the clone's root without `WB_*` and `GIT_*` variables. It passes only with exit status 0 and a unittest summary (`Ran N tests`, N > 0) on stderr, within `--timeout` (default 1800 s). **`CMD` runs the adopted code on the host with no added isolation.** The repository is then checked again, and the tested tree is committed with `WB-Run:` and `WB-Candidate:` lines.

`rollback` requires HEAD to be that run's landing commit and the work tree to be clean, and adds a new commit with the parent's tree; history is not rewritten.

Success prints one JSON line `{commit, parent}`. A refusal exits 1, prints nothing on stdout, and stderr starts with one of `source_not_found`, `not_adopted`, `candidate_mismatch`, `base_mismatch`, `repo_dirty`, `patch_rejected`, `paths_mismatch`, `tests_failed`, `commit_failed`, `not_landed`. A failed commit step restores the repository; if it cannot, the message says so. An added file is never written over an existing one. Repository commit hooks are not run, the commit identity is `workbench`, user and system git config are ignored, and `apply` and `rollback` push and sync nothing.

SIGTERM, SIGINT or SIGHUP sent to `apply` kills the whole test process group, removes the temporary `wb-land-*` directory, prints one line on stderr naming the signal and exits 128 + the signal number with nothing on stdout; the repository is left unchanged. A signal that was already ignored (as under `nohup`) stays ignored, and once the commit has landed `apply` still reports success. SIGKILL cannot be handled inside the process, so `apply` itself starts a small cleanup process outside the repository (you install and run nothing): if `apply` is killed, it kills the test process group and removes the directory within 60 s. No cleanup process remains after a normal end. Limits: a test process that starts its own session is not in the group and survives; if the cleanup process is killed too (for example with a whole container or cgroup), processes and the directory are left behind; SIGKILL during the short commit step can leave the repository in a state to check by hand.

### Copying HEAD to a run directory (`sync` / `unsync`)

Also human-run on the host. `sync` writes the files HEAD tracks under `workbench/` into the target directory (`workbench/land.py` goes to `TARGET/land.py`), with HEAD's bytes and executable bit; `unsync` undoes one `sync`. Neither command stops or starts any process: stop the runs before syncing, and start them by hand afterwards.

```sh
python3 -B workbench/land.py sync --repo DIR --target DIR --runs DIR --backup NEWDIR [--replace PATH]...
python3 -B workbench/land.py unsync --target DIR --runs DIR --backup DIR
```

Success prints one JSON line: `{commit, written, stale, backup}` from `sync`, `{restored, removed, backup}` from `unsync`; paths are relative to the target, without `workbench/`. `sync` needs a clean work tree (a detached HEAD is fine). Both refuse while `--runs` or a direct subdirectory of it has a `pids` entry.

- Local changes: a file that would be rewritten (or a path HEAD adds that already exists) whose content is in no version of that path in HEAD or its ancestors. `sync` lists them all and writes nothing. Agree to each with a repeated `--replace PATH`; there is no option to replace all. A mode difference alone is not a local change.
- Files HEAD does not have are never changed or deleted. Those that history once tracked are listed in `stale` for you to handle; other untracked files are not mentioned.
- Backup: `--backup` must not exist, and must be outside the target and the repository. It is a new mode 700 directory with the original bytes under `files/` and `manifest.json` (commit, target, modes, hashes, added files and directories), all fsynced before the target changes. It is never deleted by `unsync`; remove it yourself when you no longer need it.

A refusal exits 1, prints nothing on stdout, and stderr starts with: `source_not_found` (no repository, runs directory or `workbench/` in HEAD), `repo_dirty`, `local_changes`, `target_unsafe` (a symlink or non-directory where a file or its parent should be, a target that is missing or inside the repository, or not the backup's target), `run_active`, `backup_exists`, `backup_unsafe` (backup inside the target or repository, or without a parent), `target_busy` (another `sync`/`unsync` is running on this target), `sync_failed`, `backup_incomplete`, `unsync_failed` (I/O error).

A `sync` that fails while changing the target restores it and keeps the backup (a failure while the backup is being built removes it); if the restore is incomplete, stderr names the paths and the `unsync` command to run after fixing the cause. SIGTERM, SIGINT or SIGHUP during `sync` also restores the target (the backup is kept once complete, and removed if the signal came while it was being built) and exits 128 + the signal number with nothing on stdout; a signal after the last file is in place leaves the sync successful. `unsync` obeys a signal only before its first write, then finishes. An already ignored signal stays ignored.

Recovery after SIGKILL or power loss: run `unsync` with the same `--target` and `--backup` (runs still stopped). It also removes leftover `.wb-sync-*.tmp` files and can be repeated. `backup_incomplete` (no backup, or a partial or damaged one) after an interrupted `sync` means the target was not changed; delete the partial backup and sync again. `unsync` writes nothing and reports `local_changes` if any file was edited since the `sync`.

## Handing over to the next round (`handoff_round.py`)

Human-run on the host, once a run is adopted and its next-task draft approved. One command stops the run, lands the adopted patch, archives `fixtures/<task>/TASK.md` as `rounds/R<n>-TASK.md`, installs the draft, fast-forwards the repository, syncs the run directory and writes the next start script. It starts nothing.

```sh
python3 -B workbench/handoff_round.py run --root <root> --repo DIR --live DIR [--host HOST] [--backup NEWDIR] [--timeout SECONDS] [--again]
python3 -B workbench/handoff_round.py verify-record --record <runs>/handoff-record.jsonl
```

`<runs>` is the parent of `<root>`. Everything else comes from the ledger (read-only; exactly one `adopted` run) and `<root>/next-task`. `--live` is the run directory, outside the repository and without `.git`; `--backup` defaults to `<runs>/handoff-backup-<run_id>`. The host is `--host`, else the one in `<root>/pids`, else the one an earlier attempt recorded, else 127.0.0.1.

HEAD may also be the early landing commit of this run (`resident_loop.py --land-on-adopt`): one parent, the run's base, with its `WB-Run:` and `WB-Candidate:` lines and exactly the tree of base + patch. S3 then does not apply the patch again, and S4 runs and counts the tests of that commit in a throwaway clone. Any other commit is refused with nothing changed.

Steps: S1 checks; S2 `resident_setup.py --stop` (never forced); S3 `land.py apply` and S4 test count, S5 the two task commits, all in a temporary clone; S6 `--ff-only` to the result; S7 `land.py sync`, then the tests in the run directory; S8 `<runs>/next-start-<run_id>.sh`. Tests run through `handoff_count.py`, which requires the number discovered to equal the number run, above zero, and the same in the clone and in the run directory. Their counts are in `<runs>/handoff-logs/<run_id>.log`. **They run adopted code on the host with no added isolation.**

Exit status: 0 done; 1 failed before the fast-forward, repository and run directory unchanged (the run may already be stopped); 2 failed after it: the run directory was restored from the backup and a new commit with the base tree added (history only grows); 3 `rollback_failed`: that recovery failed, and stderr lists the paths and the `unsync` command. The first stderr line starts with the error code. Backups and the record are never deleted.

Run the same command again to resume. Before the fast-forward it starts over; after it (killed, or exit 3 once the cause is fixed) it only finishes S7 and S8, using a new backup `...-2`, `-3`. A run that was recovered is refused unless `--again` is given, which tests and lands the same adoption once more.

The record has one JSON line per step start and end, each with the SHA-256 of the previous line. `verify-record` reports changed lines (`record_broken`, with the line number), but the chain cannot detect an edit to the last line or lines removed from the end. Its `shadow` field says what an automatic ruling would have been (by path class and evidence); it changes nothing.

## Keeping resident TUIs going round after round (`resident_loop.py`)

Human-run on the host, from the LIVE copy. It gives E and V a fixed directory each; once the current run's draft is approved and exported, it runs `handoff_round.py`, runs the new start script and points both TUIs' env files at the new run. Adoption and draft approval stay with the human, or with a delegate under monitored delegation.

```sh
python3 -B resident_loop.py init --resident DIR --root <root>     # once; prints DIR/E/run.sh and DIR/V/run.sh
python3 -B resident_loop.py run --resident DIR --repo DIR --live DIR [--once] [--interval SECONDS] [--land-on-adopt] [--allow-delegate]
python3 -B resident_loop.py reset --resident DIR                  # after fixing the cause of a failure_limit
```

Both flags are off by default:

- `--land-on-adopt`: once the run is adopted, land its patch on `--repo` as one local commit (`land.py apply`), before the draft is approved. **The adopted code then runs on the host with no added isolation.** The commit stays if the draft is rejected; `land.py rollback` undoes it.
- `--allow-delegate`: a delegate's adoption or approval counts like yours. Alone it never lands early. A policy adoption triggers nothing when either flag is on.

A decision or export that does not allow the next round is printed and recorded with a reason code; it is not a failure. It never forces, replaces, re-lands or pushes anything. Usage, exit codes and limits: [docs/guides/resident-ev.md](docs/guides/resident-ev.md).

## Congress 旁观（`congress_watch.py`）

只旁观不生效：不改变任何审批、采纳或权限规则，也不向 E、V 提供结果。由人在决定前于宿主机手动运行。

```sh
python3 -B workbench/congress_watch.py bills [--congress DIR]    # 生效法案（默认 ~/workspace/congress）
python3 -B workbench/congress_watch.py check --ledger <root>/ledger.sqlite --run <run_id> --record FILE [--congress DIR]
python3 -B workbench/congress_watch.py report --record FILE --ledger <root>/ledger.sqlite [--ledger ...]
```

- `bills`：只列最后一条签署为 approve、文本与签署 sha256 相符且未过期的法案。不运行 `congress.py`，不写 Congress 目录。
- `check`：只接受 `awaiting_decision` 或 `decision_deferred` 的运行，对每件生效法案的每条条件记“满足、不满足、缺失”及证据 id。只有程序能从账本核实的才算数，没有对应检查一律记缺失。其中 B-0003 v2 第 5 条和 B-0005 v2 第 2 条依据 runner 证据中的 `full_tests`（基线与候选的全量测试对比）核实，读取时重新校验；证据缺少、不完整或不一致时记缺失。基线有失败或未执行的用例时，B-0005 v2 第 2 条也记缺失，并注明应交用户。
- `report`：只读对照旁观结论与人的实际决定。
- 记录 `FILE` 是独立的只追加 JSONL（权限 600，逐行哈希链），不要与 `handoff-record.jsonl` 共用。哈希链发现不了只改最后一行且格式仍合法的改动。
- 失败时 stdout 为空，stderr 以错误码开头，退出码 1。

看板也可以只读显示这份记录：由人在启动服务前设置 `WB_CONGRESS_DIR`（Congress 目录）和 `WB_CONGRESS_RECORD`（上面的 `FILE`）。两者只在启动时读取一次，任一未设或为空即停用。

- `GET /ui/runs/<id>/congress`：仅限 admin 或该 run 的观察者，只读。`status` 为 `disabled`（未启用）、`error`（读取失败，不给部分结果）、`no_record`（没有记录文件）、`not_observed`（本 run 尚未旁观）或 `ok`。
- 页面位置：“轮次记录”标签页的“Congress 旁观”区，只显示文本，没有任何操作按钮。
- 服务从不运行 `check`；`check` 仍由人手动运行。

## Files

- `workbench.py`: server, ledger, inbox, idempotency, scopes, read-only dashboard endpoints.
- `dashboard.html`: self-contained dashboard page served at `GET /ui` (token pasted into the page).
- `wb`: stdlib CLI client (`WB_URL`, `WB_TOKEN` from env; prints JSON; never prints the token).
- `handoff.py`: human-run export of a finished run's experience bundle (read-only on the ledger).
- `nexttask.py`: offline `select` / `render` / `export` of a sourced next-task draft from a bundle.
- `wrapup.py`: human-run `show` / `export` of a wrap-up's next-task draft (read-only on the ledger); the server reuses its export on approval.
- `land.py`: human-run `apply` / `rollback` of an adopted patch as a local commit (read-only on the ledger), and `sync` / `unsync` of HEAD's `workbench/` to a run directory, with backup.
- `handoff_round.py`: human-run hand-over from an adopted run with an approved draft to a ready start script.
- `landing.py`: recognises the early landing commit, for `handoff_round.py` and `resident_loop.py`.
- `resident_loop.py`: human-run `init` / `run` / `reset` that hands an approved run over, starts the next one and switches the resident TUIs to it.
- `envfile.py`: reads the `KEY=VALUE` env files used by `wb` and `resident_loop.py`; parsed, never executed.
- `handoff_count.py`: runs the tests for `handoff_round.py` and notes the discovered and run counts.
- `container_cmd.py`: builds the `docker run` commands for the E and V TUIs and `container-mounts.json`; starts nothing.
- `worker.py`: scripted V/E/runner pull clients (use only `wb`).
- `demo.py`: pull-only demo harness.
- `skill/workbench/SKILL.md`: agent skill for the inbox -> handle -> submit -> ack loop.
- `codetask.py`: file maps, caps, sha256, fixture loading, patch validation, `git` helpers. Git on candidate trees ignores user and system config; after a patch, file modes are set explicitly from the snapshot's exec list and the patch headers.
- `runner_code.py`: trusted docker runner and pass rule for code runs.
- `fulltests.py`: builds, compares and validates the `full_tests` evidence object; runs nothing.
- `runner_tests_check.py`: compares the [documented tests](docs/guides/runner-tests.md) that cannot run in the runner with one `full_tests` result; runs nothing.
- `demo_code.py`: code-task demo (fixtures/textstats; bad patch -> holdout fail, good patch -> pass).
- `fixtures/textstats/`: buggy module (`repo/`), `TASK.md`, `fixture.json`, `acceptance/{public,private}/`, `scripted/patch_{bad,good}.diff`.
- `demo_durafmt.py`, `fixtures/durafmt/`: second, independent fixture (duration helpers) run through flywheel-v1 (fail -> new plan -> pass); per-fixture plan text lives in `worker.WF`.
- `nanopi_e.py`: **legacy** earlier `nanopi -p` adapter. Not wired into the demo or worker (it predates tokens and the inbox). Kept unchanged.

## Limitations

- Same-UID process isolation only, unless you start the TUIs with the printed container commands. Tokens are demo credentials, not production auth; the database file is readable by the same user.
- No leases: a client may handle an item twice if it crashes between submit and ack (at-least-once). Deferred.
- No crash recovery for in-flight client processes. Durability is SQLite commits: a test kills the server process and restarts it on the same DB file; inbox, acks and timeline survive.
- No tenant isolation. Holdout protection is a server-side view filter plus a container boundary for candidate code; agents themselves are not sandboxed unless started with the container commands, and there V still has docker rights.
- Loopback by default (`WB_HOST` / `--host` for the LAN); no HTTPS.
- The "artifacts" are the payloads of typed transitions (`acceptance_frozen`, `candidate_ready`, `evidence_ready`, `verdict`). There is no separate artifact endpoint.

The method-improvement loop (`method_loop.py`, off by default, run by a human) is described in [docs/guides/method-loop.md](docs/guides/method-loop.md).

## One-command resident E/V start (`wb-start.sh`)

```sh
./wb-start.sh nanopi-workbench   # refused until its placeholder TASK.md is replaced
./wb-start.sh durafmt            # validates fixtures/durafmt, starts E/V run under ../../workbench-runs/durafmt
<root>/E/run.sh                  # terminal 1 (absolute path, runs from any cwd)
<root>/V/run.sh                  # terminal 2
cat <root>/observer.token        # dashboard token (never printed by the script)
./wb-start.sh stop durafmt       # stops the runner and server of that run; data kept
                                 # (add --force to stop a run whose wrap-up is unfinished)
```

Env: `WB_HOST` (default 127.0.0.1; for LAN access set it to this machine's LAN address), `WB_RUNS_DIR` (default `workbench-runs` next to the repository), `WB_MODEL_E`, `WB_MODEL_V`. A run root that already has a `pids` file is refused; a stopped old root gets a new timestamped directory. `WB_EXPERIENCE` and `WB_EXPERIENCE_SHA256` are forwarded for an experience import (see above). Thin wrapper over `resident_setup.py`.

### E and V in containers

After a start, `wb-start.sh` and `resident_setup.py` also print one `docker run` command for E and one for V. Paste each into its own terminal instead of running `run.sh`. The scripts never start these containers themselves. The mounts of both commands are listed in `<root>/container-mounts.json`. A role whose command would be unsafe or cannot be built gets `container R: not generated: REASON`; the run itself and `run.sh` are not affected.

| Variable | Default | Meaning |
|---|---|---|
| `WB_CONTAINER_IMAGE` | `claude_sandbox:3.2-rc-rust` | local image; never pulled |
| `WB_CONTAINER_NANOPI` | `--nanopi-bin` (`nanopi`) looked up on `PATH` | nanopi program, mounted read-only at the same path |
| `WB_CONTAINER_ACCOUNTS` | `~/.nanopi` | directory with `accounts.toml` and optionally `accounts/`, mounted read-only |
| `WB_CONTAINER_DOCKER_SOCK` | `/var/run/docker.sock` | docker socket, mounted for V only |
| `WB_CONTAINER_CONFIG_E` | none | copied to E's container home as `.nanopi/config.toml` |
| `WB_CONTAINER_CONFIG_V` | none | copied to V's container home as `.nanopi/config.toml` |
| `WB_CONTAINER_MCP_V` | none | copied to V's container home as `.nanopi/mcp.json` |

Empty means unset; a relative path is relative to the directory of the call.

- **E** does not get V's directory, the ledger, V's env file, the observer token or the docker socket, and `fixtures/*/acceptance/private` is masked. E is refused when a mount would expose one of these, for example with a run directory below `/tmp` or inside `workbench/`.
- **V still has docker rights** through the mounted socket, and can reach the whole host through them. V's container is not a security boundary.
- **V uses the host network**, because a browser service on the LAN must open test pages that V starts. Risks: V reaches the host's loopback services, and ports V listens on at non-loopback addresses are exposed to the LAN. E uses the host network only while the server is on loopback (with a warning), otherwise docker's bridge.

Before you merge a change to this feature, do the manual check with real containers in [docs/guides/resident-ev.md](docs/guides/resident-ev.md#3-run-the-tuis-in-containers), which also has the refusal rules and config copying.
