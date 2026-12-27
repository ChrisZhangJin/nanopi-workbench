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
| `ROOT/runner.log`, `ROOT/pids` | background runner output and process ids for stop |

Setup prints the two launch commands, the trust step and the dashboard URL. It never prints token values.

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

## 3. Dashboard

Open the URL printed by setup (`http://127.0.0.1:PORT/ui`) and paste the contents of `ROOT/observer.token`
into the page. The token is kept in `sessionStorage` for the tab and never placed in the URL. The page is
read-only; private/holdout content stays hidden unless you tick "reveal private".

```sh
cat ROOT/observer.token     # view it locally; do not paste it into logs or commits
```

## 4. Stop

```sh
python3 -B REPO/workbench/resident_setup.py --stop ROOT
```

This stops the runner loop and, if setup started it, the server. It only signals processes whose
command line matches, then removes `ROOT/pids`. Run data stays in `ROOT`. Quit the two TUIs with their
normal exit.

## 5. Known weak-isolation caveats

- **Watch token visibility.** `WB_WATCH_TOKEN` is in the env of the nanopi process, so the model's `bash`
  tool can read it. The watch token can only read the inbox summary (count and keys), so the exposure is
  low risk, but it is not secret from the model.
- **Same-UID isolation.** E, V, the runner and the server run as the same OS user. E's shell can read
  `ROOT/ledger.sqlite`, `ROOT/env/V.env` and other roles' files. Tokens are demo credentials, not
  production auth. The role separation is a protocol convention, not a security boundary.
- **Runner trust.** The runner loop is trusted code. It uses docker for candidate tests, and docker-group
  access is root-equivalent.
- **Loopback only.** The server binds to 127.0.0.1 and has no TLS.

## 6. Troubleshooting

- `ignored 1 project [[watch]]`: project not trusted; launch with `-a` or answer the trust prompt.
- Watch in backoff or paused: run `/watch` in the TUI; check `wb inbox --watch` by hand with the env loaded.
- No work moving: `tail ROOT/runner.log` and `ROOT/server.log`.

## 7. Round after round (`resident_loop.py`)

`resident_loop.py` keeps one E TUI and one V TUI open across rounds. Run it from the **LIVE copy** of
`workbench/`: `run.sh` and the watch use the `wb` beside `resident_loop.py`, and the handoff is run by the
`handoff_round.py` beside it.

```sh
cd LIVE   # the run directory's workbench/
python3 -B resident_loop.py init --resident ~/resident --root ROOT   # ROOT: the run that is running now
~/resident/E/run.sh    # terminal 1 (extra arguments such as --model NAME go to nanopi)
~/resident/V/run.sh    # terminal 2
python3 -B resident_loop.py run --resident ~/resident --repo REPO --live LIVE   # terminal 3
python3 -B resident_loop.py reset --resident ~/resident   # only after fixing the cause of a failure_limit
```

`init` needs a `ROOT` with `pids` and both env files, refuses an existing `DIR` and starts nothing. Each role
gets `DIR/<role>/wb.env` (mode 600), a watch config and `run.sh`; `DIR/current` names the run in use. The TUIs
read the env file through `WB_ENV_FILE`, so a switch needs no restart.

`run` checks at once and then every `--interval` seconds (default 30); `--once` checks once. Nothing happens
until the current run's wrap-up is `approved` and `ROOT/next-task` holds `TASK.next.md` and `bundle.json`. Then
it hands over, runs `<runs>/next-start-<run_id>.sh`, waits up to 15 s for the new run's server and switches. A
killed or interrupted loop can simply be run again; a handoff or start that was running goes on by itself.
**Adoption and draft approval stay with the human**, in V's TUI. Steps are in `DIR/loop-record.jsonl`.

| Exit status / message | Meaning |
|---|---|
| 0 | switched, or nothing to do (`--once`); `reset` or `init` done |
| 1, `busy: another loop holds ...` | one loop (`run` or `reset`) per `DIR`; nothing was changed |
| 1, `busy: a step of an earlier loop ...` | the handoff or start of a killed loop still runs; try again later |
| 1, `failure_limit: ...` | 3 failed steps for this run; both modes stop. Fix the cause, then `reset` |
| 1, another code | a handoff code (see the README), `start_failed`, `no_new_run`, `scan_failed` (a run's `pids` cannot be read), `run_ambiguous` or `new_run_unconfirmed` |
| 130 / 143 | interrupted by SIGINT / SIGTERM; the running step goes on |

Without `--once` the loop retries a failed step at the next check until the limit. Only a completed switch or
`reset` clears the count. After `run_ambiguous` stop the extra run yourself; after `new_run_unconfirmed` check the
new run's server (the loop does not start it again while its `pids` file is there).

**Do not mix a hand-made handoff and start with the loop** for the same resident directory: the loop only
accepts a run that appeared after its own handoff step, and `DIR/current` would not follow yours.

The `run.sh` written by `resident_loop.py` does **not** set `TMPDIR`. A terminal started from it must run
`export TMPDIR="$(wb tmpdir)"` itself, and again after each round change. Before V freezes acceptance, `wb leakcheck`
must pass (exit 0); `wb stage` and `wb record timing` work as in the README.

Behaviour with a real nanopi across several rounds is untested; the tests use fake handoff and start scripts.
