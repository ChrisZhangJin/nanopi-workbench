# Resident E/V flywheel: two nanopi TUIs with watch sidecars

This guide starts one code run that two long-lived nanopi TUI sessions (E and V) work on, with a
`[[watch]]` sidecar in each that only nudges the session when work arrives. The runner is a
scripted background loop, not an LLM. Nothing here launches nanopi for you.

Requires: nanopi 0.19.3 or later on `PATH`, Python 3.12 (stdlib only), Docker optional (without it the
runner posts `inconclusive` evidence).

## 1. Set up

`REPO` below is the root of this repository and `ROOT` is the run directory.

```sh
cd REPO/workbench
python3 -B resident_setup.py --root ~/resident-ev --model-e NAME --model-v NAME   # --model-* optional
```

Options: `--port N` (server port, default ephemeral), `--url URL` (reuse a running server; needs
`WB_ADMIN_TOKEN` in the environment), `--fixture textstats`, `--max-candidates 3`, `--nanopi-bin PATH`,
`--workflow NAME` (`flywheel-v1`, `flywheel-v2`, or `auto`: `WB_WORKFLOW`, then the fixture's `"workflow"`, then
`flywheel-v1`; `wb-start.sh` uses `auto`'s rule). Without `--workflow` the run is a plain run.

Setup creates:

| Path | Contents |
|---|---|
| `ROOT/ledger.sqlite`, `ROOT/server.log` | workbench state and server log |
| `ROOT/env/E.env`, `ROOT/env/V.env` | mode 600: `WB_URL`, `WB_TOKEN` (role), `WB_WATCH_TOKEN`, `PATH` |
| `ROOT/observer.token` | mode 600: dashboard observer token |
| `ROOT/E/.nanopi/config.toml`, `ROOT/V/.nanopi/config.toml` | one `[[watch]]` each |
| `ROOT/container-mounts.json`, `ROOT/container/` | mounts of the container commands; container homes and temp directories (section 3) |
| `ROOT/runner.log`, `ROOT/pids` | background runner output and process ids for stop |

Setup prints the two launch commands, the trust step, the dashboard URL and two container commands (section 3). It never prints token values.

## 2. Launch the two TUIs

Each role runs in its own terminal, in its own workdir, with only its own env file loaded:

```sh
# terminal 1 (E)
cd ROOT/E && set -a && . ../env/E.env && set +a && unset WB_ADMIN_TOKEN NANOPI_AGENT_ID NANOPI_PARENT_PID NANOPI_ROLE NANOPI_BRIEF && TMPDIR="$(REPO/workbench/wb tmpdir)" && export TMPDIR && nanopi -a --skill REPO/workbench/skill/workbench -S -C

# terminal 2 (V)
cd ROOT/V && set -a && . ../env/V.env && set +a && unset WB_ADMIN_TOKEN NANOPI_AGENT_ID NANOPI_PARENT_PID NANOPI_ROLE NANOPI_BRIEF && TMPDIR="$(REPO/workbench/wb tmpdir)" && export TMPDIR && nanopi -a --skill REPO/workbench/skill/workbench -S -C
```

`-S` and `-C` mirror `nanopi_roles.py` (no global skills or context files). The `--model` flags
printed by setup are added only when you passed `--model-e` / `--model-v`.

The launch line of a one-off run sets `TMPDIR` to `wb tmpdir` before nanopi starts; if
`wb tmpdir` fails, nanopi does not start. Inside the session, run `export TMPDIR="$(wb tmpdir)"` again whenever the round
changes. `wb leakcheck` must pass (exit 0) before V freezes acceptance; `wb record timing` shows only that role's stages.

### Trust the project

nanopi runs a project `[[watch]]` only when the project is trusted. `-a` trusts `ROOT/E/.nanopi/` and
`ROOT/V/.nanopi/` for that run only. To trust them permanently, use the trust mechanism in the nanopi README (the decision is saved under
`~/.nanopi/trust/`; the exact TUI prompt wording was not verified). Without trust, nanopi reports
`project not trusted; run with -a` and the project watch does not poll.

### Watch behaviour

Each `config.toml` holds:

```toml
[[watch]]
name     = "workbench"
command  = "WB_TOKEN=$WB_WATCH_TOKEN /abs/path/wb inbox --watch"
interval = "30s"
timeout  = "10s"
cooldown = "60s"
max_notices_per_hour = 20
notify   = "Workbench has {count} new work item(s); run `wb next`."
```

- The command reads only the watch token (inherited from the env file). It prints `{"count":N,"keys":[...]}`
  and never acks.
- A notice `[watch workbench] Workbench has N new work item(s); run wb next.` appears in the session when
  new work arrives. The session then runs `wb next` with its role token.
- `/watch` in the TUI lists state, last count and failures. `/watch run workbench` polls now.
- Watches run only in the TUI: not with `-p`, not in agent children, and not with `--no-watch` or `--no-hooks`.

### Human decision (in V's TUI)

The run is created with `human_gate=v_relay`. At `awaiting_decision` V summarizes the candidate in Chinese, asks 采纳 or 驳回 (with a reason) and ends its turn; answer in that TUI. V records it as relayed by V (the server cannot verify who typed it). The watch notifies once per item id, so a pending decision does not wake V again; after a restart, `/new` or `/resume` it is noticed again.

## 3. Run the TUIs in containers

Setup and `wb-start.sh` also print, for each role, a `docker run` command that starts the same TUI in a container.
Nothing starts it for you: paste it into a terminal instead of the launch command of section 2.

```text
container E (docker run):
  docker run --rm -it --pull never --user UID:GID --cap-drop ALL ... IMAGE bash -c '...'
container V: not generated: REASON
```

The second form means that the command was refused. The start still succeeds and the commands of section 2 still work.

### Settings

Environment variables, read at setup. Empty means unset; a relative path is relative to the directory of the call.

| Variable | Default | Meaning |
|---|---|---|
| `WB_CONTAINER_IMAGE` | `claude_sandbox:3.2-rc-rust` | local image; never pulled |
| `WB_CONTAINER_NANOPI` | `--nanopi-bin` (`nanopi`) looked up on `PATH` | nanopi program, mounted read-only at the same path |
| `WB_CONTAINER_ACCOUNTS` | `~/.nanopi` | directory with `accounts.toml` and optionally `accounts/`, mounted read-only |
| `WB_CONTAINER_DOCKER_SOCK` | `/var/run/docker.sock` | docker socket, mounted for V only |
| `WB_CONTAINER_CONFIG_E` | none | copied to E's container home as `.nanopi/config.toml` |
| `WB_CONTAINER_CONFIG_V` | none | copied to V's container home as `.nanopi/config.toml` |
| `WB_CONTAINER_MCP_V` | none | copied to V's container home as `.nanopi/mcp.json` |

`~/.nanopi` is that of the user who runs setup. A missing nanopi program, accounts directory or `accounts.toml`
refuses both roles, and so does starting as root.

### What is mounted

`ROOT/container-mounts.json` lists the exact mounts of both commands (`roles.E`, `roles.V`: `generated`, `reason`,
`image`, `network`, `user`, `mounts`).

- Writable: `ROOT/<role>`, `ROOT/container/<role>/home` (at `/home/nanopi`) and `ROOT/container/<role>/tmp` (E: at
  `/tmp`; V: at its own path, with `WB_TMP_ROOT` set to it). V also gets the docker socket if it exists; if not, V's
  command is printed without it and with a warning.
- Read-only: the role's own env file, `workbench/`, the nanopi program and the account files.
- Masked by an empty read-only tmpfs: `workbench/.nanopi` for both (created empty if missing; both roles are refused if
  it is a file or a symlink), and for E every `fixtures/*/acceptance/private` that exists at setup. Start again after
  adding a fixture.

In the container V's `wb leakcheck` scans V's own temp root, not `ROOT/container/E/tmp`.

### When E is refused

All symlinks are resolved first. E is refused if one of its mount sources equals, contains or lies in `ROOT/V`,
`ROOT/container/V`, `ROOT/ledger.sqlite`, `ROOT/env/V.env`, `ROOT/observer.token`, the host's `/tmp` or the docker
socket, or if it equals or contains the parent directory of `workbench/`. A source other than `workbench/` itself may
not lead to a masked directory either. So a `ROOT` below `/tmp` or inside `workbench/` gives no E command; V is
still generated. `WB_CONTAINER_CONFIG_E` may not lead to V's directories, the ledger, V's env file, the observer token
or the docker socket, nor into any existing `fixtures/*/acceptance/private` directory; a refused file is neither read
nor copied.

### Config files

`WB_CONTAINER_CONFIG_E`, `WB_CONTAINER_CONFIG_V` and `WB_CONTAINER_MCP_V` are copied (mode 600) into the role's
container home, not mounted. An entry that already exists there, even a dangling symlink, is kept. A given file that
cannot be read refuses that role only. Without a config file the command is generated with a warning.

### Network and docker rights

- **V always uses the host network**: a browser service on the LAN must open test pages that V starts. The risks:
  V reaches the host's loopback services, and ports V listens on at non-loopback addresses are exposed to the LAN.
- **E** uses the host network, with a warning, only when the server URL is a loopback address; E then reaches the
  host's loopback services too. With a LAN address (`WB_HOST`) E uses docker's bridge network.
- **V still has docker rights.** With the socket V can start any container and so read and change anything on the
  host. The container keeps V's mistakes in one place; it does not confine V.

### Manual check before merging

The tests only inspect the printed commands. Before merging a change to them, a human does this manual check with real
containers, on a run whose `ROOT` is outside `/tmp`:

1. Start a run, compare both commands with `ROOT/container-mounts.json`, and start both containers.
2. In both TUIs: nanopi starts with its account, `wb whoami` names the right role, and the watch polls (`/watch`).
3. In E's container, `ls` shows no `ROOT/V`, `ROOT/container`, `ROOT/ledger.sqlite` or `ROOT/observer.token`, and
   `ROOT/env` holds only `E.env`.
4. In E's container there is no `/var/run/docker.sock`, and `/tmp` does not show the host's files.
5. In E's container every `workbench/fixtures/*/acceptance/private` and `workbench/.nanopi` is empty, and writing
   below `workbench/` fails.
6. In V's container `docker version` reaches the daemon, and a page V serves opens in the browser service.
7. Quit both TUIs, run the stop command and confirm that the containers are gone (`docker ps`).

## 4. Dashboard

Open the URL printed by setup (`http://127.0.0.1:PORT/ui`) and paste the contents of `ROOT/observer.token`
into the page. The token is kept in `sessionStorage` for the tab and never placed in the URL. The page is
read-only; private/holdout content stays hidden unless you tick "reveal private".

```sh
cat ROOT/observer.token     # view it locally; do not paste it into logs or commits
```

## 5. Stop

```sh
python3 -B REPO/workbench/resident_setup.py --stop ROOT
```

This stops the runner loop and, if setup started it, the server. It only signals processes whose
command line matches, then removes `ROOT/pids`. Run data stays in `ROOT`. Quit the two TUIs with their
normal exit.

## 6. Known weak-isolation caveats

- **Watch token visibility.** `WB_WATCH_TOKEN` is in the env of the nanopi process, so the model's `bash`
  tool can read it. The watch token can only read the inbox summary (count and keys), so the exposure is
  low risk, but it is not secret from the model.
- **Same-UID isolation.** This applies to the launch commands of section 2; for the container commands see
  section 3. E, V, the runner and the server run as the same OS user. E's shell can read
  `ROOT/ledger.sqlite`, `ROOT/env/V.env` and other roles' files. Tokens are demo credentials, not
  production auth. The role separation is a protocol convention, not a security boundary.
- **Runner trust.** The runner loop is trusted code. It uses docker for candidate tests, and docker-group
  access is root-equivalent.
- **No TLS.** The server binds to 127.0.0.1 by default. With `--host` / `WB_HOST` set to a LAN address, tokens cross
  the LAN in plain HTTP.

## 7. Troubleshooting

- `ignored 1 project [[watch]]`: project not trusted; launch with `-a` or answer the trust prompt.
- Watch in backoff or paused: run `/watch` in the TUI; check `wb inbox --watch` by hand with the env loaded.
- No work moving: `tail ROOT/runner.log` and `ROOT/server.log`.

## 8. Round after round (`resident_loop.py`)

`resident_loop.py` keeps one E TUI and one V TUI open across rounds. Run it from the **LIVE copy** of
`workbench/`: `run.sh` and the watch use the `wb` beside `resident_loop.py`, and the handoff is run by the
`handoff_round.py` beside it.

```sh
cd LIVE   # the run directory's workbench/
python3 -B resident_loop.py init --resident ~/resident --root ROOT   # ROOT: the run that is running now
~/resident/E/run.sh    # terminal 1 (extra arguments such as --model NAME go to nanopi)
~/resident/V/run.sh    # terminal 2
python3 -B resident_loop.py run --resident ~/resident --repo REPO --live LIVE   # terminal 3
#   optional, both off by default: --land-on-adopt --allow-delegate
python3 -B resident_loop.py reset --resident ~/resident   # only after fixing the cause of a failure_limit
```

`init` needs a `ROOT` with `pids` and both env files, refuses an existing `DIR` and starts nothing. Each role
gets `DIR/<role>/wb.env` (mode 600), a watch config and `run.sh`; `DIR/current` names the run in use. The TUIs
read the env file through `WB_ENV_FILE`, so a switch needs no restart.

`run` checks at once and then every `--interval` seconds (default 30); `--once` checks once. Without flags, nothing
is merged or started until the current run's wrap-up is `approved` and `ROOT/next-task` holds `TASK.next.md` and
`bundle.json` with the approved bytes, as regular files. Then
it hands over, runs `<runs>/next-start-<run_id>.sh`, waits up to 15 s for the new run's server and switches. A
killed or interrupted loop can simply be run again; a handoff or start that was running goes on by itself.
**Adoption and draft approval stay with the human**, in V's TUI, unless you enabled delegation (section 9). Steps and
stops are in `DIR/loop-record.jsonl`.

**Whose decision.** The adoption is the delegate's or a policy's if the ledger says so, else the human's (also when V
relayed it). The latest approval of the draft says who approved.

- A delegate's adoption or approval triggers nothing without `--allow-delegate`; with it, it counts like the human's.
  After your adoption, a draft approved by the delegate may still be landed with `--land-on-adopt` alone, but is not
  handed over.
- A policy adoption never lands early, and with either flag on nothing is handed over or started. Without flags an
  approved draft is handed over as before.

**Early landing (`--land-on-adopt`).** Once the run is adopted, the loop step `land` runs `land.py apply` on `REPO`:
one local commit (`WB-Run:`, `WB-Candidate:`), with the tests of the patched tree run and counted by
`handoff_count.py` (log `DIR/land-<run_id>.log`). **This runs adopted code on the host with no added isolation.**
The run is not stopped and no round starts before the draft is approved; the handoff then starts from that commit.
The commit stays if the draft is rejected or sent back; `land.py rollback` undoes it. A failed `land` changes nothing
and counts toward `failure_limit`. A loop killed after the commit records it at the next check. Nothing is pushed.

| Exit status / message | Meaning |
|---|---|
| 0 | switched, or nothing to do (`--once`); `reset` or `init` done |
| 0, `policy_adopted: ...` | a flag is on and a policy adopted: run `land.py` or `handoff_round.py`, or drop the flags |
| 0, `delegate_decided: ...` | a delegate decided and `--allow-delegate` is off: add it, or go on by hand |
| 0, `draft_rejected: ...` | the draft was rejected: write and start the next task yourself |
| 0, `draft_revise: ...` | a revision was asked for: wait for V's new proposal, then answer it |
| 0, `not_exported: ...` | a next-task file is missing or not a regular file: run `wrapup.py export` (message) |
| 0, `export_mismatch: ...` | a next-task file differs from the approved bytes: move `next-task/` aside and export again |
| 1, `busy: another loop holds ...` | one loop (`run` or `reset`) per `DIR`; nothing was changed |
| 1, `busy: a step of an earlier loop ...` | the handoff or start of a killed loop still runs; try again later |
| 1, `failure_limit: ...` | 3 failed steps for this run; both modes stop. Fix the cause, then `reset` |
| 1, another code | a `land.py` or handoff code (see the README), `start_failed`, `no_new_run`, `scan_failed` (a run's `pids` cannot be read), `run_ambiguous` or `new_run_unconfirmed` |
| 130 / 143 | interrupted by SIGINT / SIGTERM; the running step goes on |

The first six are stops: recorded once per run and reason, not counted as failures.

Without `--once` the loop retries a failed step at the next check until the limit. Only a completed switch or
`reset` clears the count. After `run_ambiguous` stop the extra run yourself; after `new_run_unconfirmed` check the
new run's server (the loop does not start it again while its `pids` file is there).

**Do not mix a hand-made handoff and start with the loop** for the same resident directory: the loop only
accepts a run that appeared after its own handoff step, and `DIR/current` would not follow yours.

The `run.sh` written by `resident_loop.py` does **not** set `TMPDIR`. A terminal started from it must run
`export TMPDIR="$(wb tmpdir)"` itself, and again after each round change. Before V freezes acceptance, `wb leakcheck`
must pass (exit 0); `wb stage` and `wb record timing` work as in the README.

Behaviour with a real nanopi across several rounds is untested; the tests use fake handoff and start scripts.

## 9. Monitored delegation

Off by default. An agent that you or your coordinator start (the delegate) may decide on a candidate or a next-task
draft. Two senators, `nanopi -p` calls with different models, review each decision; it takes effect only if neither
opposes and at least one approves. You can still decide in V's TUI at any time, which ends a review in progress.

**Enable.** Write the permission table and start the run with it:

```json
{"format": "wb-delegation/1", "matters": {
  "candidate_adopt": {"level": "monitored", "timeout_s": 600, "expires": "2027-01-31T00:00:00+08:00",
    "senators": [{"name": "s1", "model": "acct/model-a"}, {"name": "s2", "model": "acct/model-b"}]},
  "draft_approve": {"level": "off"}}}
```

```sh
WB_DELEGATION=/path/table.json ./wb-start.sh TASK
python3 -B resident_setup.py --root ROOT --delegation /path/table.json   # default $WB_DELEGATION; "" = off
```

- Matters: `candidate_adopt`, `candidate_reject`, `draft_approve`, `draft_reject`; a missing one is `off`.
- A `monitored` matter needs all four keys: 1 to 16 `senators` in order, with at least two different models (the text
  after the last `/` counts); `timeout_s` 1 to 3600 per call; `expires` with a time zone.
- An unknown key makes the table invalid; a `full` entry stops all delegated decisions.
- With `--url`, that server must itself run with `WB_DELEGATION` (an absolute path).
- The next round is delegated only if `WB_DELEGATION` is set where its start script runs (section 8: in the
  environment of `resident_loop.py run`).

Setup writes `ROOT/env/delegate.env` and `ROOT/env/senator.env` (mode 600) and starts `senate.py` (log
`ROOT/senate.log`). Give the delegate only its own file:

```sh
export WB_ENV_FILE=ROOT/env/delegate.env
wb delegate show      # the pending matter, its material and the evidence ids that may be cited
wb delegate decide --json '{"matter":M,"sha256":H,"reason":T,"basis":T,"evidence":[ID]}' --key K
```

After two failed reviews, or when no senator is left, the matter is yours.

**Cost.** Each senator call is a paid model call: at least two per submitted decision, more with retries.

**Revoke.** Set `level` to `off` or delete the table; no restart is needed. A review in progress ends as `revoked`;
decisions already in effect stay.

**Read the log** on the host, without a token, or in the dashboard (轮次记录, 采纳审计):

```sh
python3 -B REPO/workbench/delegation.py audit --ledger ROOT/ledger.sqlite --run RUN_ID
```

**When `senate.py` has ended** nothing restarts it, and the review waits. Start it again yourself, or decide yourself:

```sh
(set -a; . ROOT/env/senator.env; set +a; exec python3 -B REPO/workbench/senate.py)   # plus your --nanopi-bin PATH
```

`--stop` does not know a `senate.py` started by hand: end it with Ctrl-C.

**After a delegate's decision** `resident_loop.py run` merges and starts nothing and prints `delegate_decided`; run
`handoff_round.py` or `land.py` yourself. With `--allow-delegate` (off by default) a delegate's decision that took
effect counts like yours: the loop hands over and starts the next round, and with `--land-on-adopt` lands the patch at
the adoption (section 8).

**Limits**

- The API permissions do not stop a process of the same system user, including a delegate on the host, from editing
  the table or the ledger. Isolate it in a container or under another system user.
- Deferred: full delegation (requesting draft changes, defer/resume; the delegate itself neither merges nor starts); other matters
  that bills reserve for the user; a trial with real-model senators, which you do on the host after landing; candidate
  code that alters the test framework or reads the recorder's keys inside the test process can still forge the
  full-tests comparison (`full_tests`, see [forged results](runner-tests.md#forged-results)).
- User only, with no interface for the delegate: the constitution, signing bills, pushing, deleting data and changing
  the permission table.
