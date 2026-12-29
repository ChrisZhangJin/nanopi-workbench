# Tests that cannot run in the runner

The runner executes the repository's tests inside a locked-down container (`runner_code.docker_argv`). That container
has no docker, so the tests below are skipped there. Each one is skipped unless `runner_code.docker_available()` finds
a docker daemon and the image it asks for.

| Test | Reason | Command |
|---|---|---|
| `test_codetask.DockerRunnerTests.test_bad_and_good_patch_in_container` | Evaluates the textstats patches in `python:3.11-slim` containers; no docker in the runner | `python3 -m unittest test_codetask.DockerRunnerTests.test_bad_and_good_patch_in_container` |
| `test_codetask.DockerRunnerTests.test_container_limits` | Asserts the real uid, network, read-only mounts and cgroup limits of a `python:3.11-slim` container | `python3 -m unittest test_codetask.DockerRunnerTests.test_container_limits` |
| `test_codetask.DockerRunnerTests.test_timeout_kills_container` | Checks with `docker ps` that a timed-out `python:3.11-slim` container is removed; needs a daemon | `python3 -m unittest test_codetask.DockerRunnerTests.test_timeout_kills_container` |
| `test_codetask.DockerDiscoveryTests.test_docker_collect_counts_and_refusals` | Expects freeze-time discovery in docker mode with `python:3.11-slim`; without docker it is the static check | `python3 -m unittest test_codetask.DockerDiscoveryTests.test_docker_collect_counts_and_refusals` |
| `test_gitsource.GitImageTests.test_freeze_patch_and_run` | Runs git inside the `wb-runner-git:local` image; needs docker and that locally built image | `python3 -m unittest test_gitsource.GitImageTests.test_freeze_patch_and_run` |
| `test_resident_setup.StartScriptWorkflow.test_start_and_stop_with_each_workflow` | `wb-start.sh textstats` refuses to start without docker and the `python:3.11-slim` image | `python3 -m unittest test_resident_setup.StartScriptWorkflow.test_start_and_stop_with_each_workflow` |

## What a machine needs

- A docker daemon that the current user can use, with `WB_DOCKER` and `WB_RUNNER_IMAGE` unset.
- The image `python:3.11-slim` locally (`docker pull python:3.11-slim`); the runner never pulls.
- For the git image test, also `wb-runner-git:local`: `docker build -t wb-runner-git:local runner_image`.
- Python 3, git and bash.

Run the commands from the `workbench` directory, and not while a runner is working on the same daemon: the timeout
test expects no `wb-run-` container to remain. A skipped test also exits 0, so check that the output does not say
`skipped`.

## Checking the list

Save a result of the runner's full tests as JSON (the `full_tests` object, or the evidence object holding it), then:

```sh
python3 runner_tests_check.py --doc docs/guides/runner-tests.md --results FILE
```

Exit 0: every listed test is skipped on the candidate, every other test passes, and there is no candidate fixture error.
Exit 1: one line per difference (`undocumented`, `passed`, `unknown`, `not_skipped`, `fixture`). A listed test that
passes is `passed`. A listed test with any other outcome than a skip (failed, error, not run, unexpected success,
expected failure, or `-` because the candidate deleted it) is `not_skipped`. `unknown` means that the id is in the
results of neither side. Exit 2: a file is unreadable, the results are invalid or incomplete, or the table is malformed.

## Forged results

The full tests are recorded by a process separate from the one that imports and runs repository code. It accepts only
authenticated records, so text that repository code writes to stdout, stderr or other descriptors is not taken as a
result; a test process that leaves early gives an incomplete object.

Repository code that alters the test framework, or reads the keys from memory, inside the test process is not prevented.
So a complete comparison without regression is information, not proof. Samples of written forgeries are kept in
`testdata/forged_full_tests/`.

## The test-only docker substitute

Some dashboard and driver tests need the runner to execute suites where there is no docker. They set `WB_DOCKER` to
`testdata/fake_docker`, which runs the command for real with the current Python **without any isolation**. It is for
tests with the repository's own fixtures only; no production code refers to it or falls back to it. It does not stand
in for the six tests above.
