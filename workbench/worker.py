#!/usr/bin/env python3
"""Scripted pull client for one role (V, E, or runner). It polls the inbox through `wb` only.

Usage: WB_URL=... WB_TOKEN=... python3 worker.py ROLE     (ROLE: V | E | runner)
Each round: `wb inbox`; chat items (info: true) are acked and never acted on; for each work item, read
`wb show --timeline`, submit one typed transition with key item-<id>, then `wb ack <id>`.
Prints the number of work items handled; exits 0 when drained.
Toy runs: candidate data is never evaluated or executed; the runner maps only the fixed `add` operation.
Code runs (run.kind == "code"): V freezes the fixture's acceptance files and applies pass_rule; E checks out
the repo with `wb checkout`, applies the scripted patch for its attempt (bad, then good) and `wb submit-patch`;
the runner hands the candidate to runner_code.py (docker-isolated; never runs candidate code on the host).
Workflow runs (run.workflow set, flywheel-v1): V freezes plan {strategy, criteria} and adds a public verdict summary;
E posts plan_ready (`wb submit-plan`, key item-<id>-plan; attempt 2 cites the latest evidence_ready seq; in a run
with imported experience it first reads `wb record experience` and sends its experience_sha256) before
its candidate; the candidate itself is still submitted with `wb submit-patch`, key item-<id>. Plan_ready writes no
inbox item, so E's item stays open until its candidate is submitted and acked.
"""
import json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")
MAX_ROUNDS = 10
# human_gate runs: V's decision or deferred item, and E's retry after a human rejection (there is no scripted answer to it);
# v3 runs: V's wrap-up and approval items (they need judgement and the human)
HUMAN_ITEMS = ("awaiting_decision", "decision_deferred", "decision_rejected", "wrapup", "wrapup_approval")
# Deterministic fixed-data candidates: attempt 1 is wrong, attempt 2 is correct.
SCRIPTED_CANDIDATES = [{"operation": "add", "a": 40, "b": 1}, {"operation": "add", "a": 40, "b": 2}]
ACCEPTANCE = {"public": {"operation": "add", "inputs": [40, 2]}, "private": {"expected": 42}}


def wb(*args):
    proc = subprocess.run([sys.executable, "-B", WB, *args], capture_output=True, text=True, env=os.environ)
    if proc.returncode != 0:
        raise SystemExit(f"wb {' '.join(args[:1])} failed ({proc.returncode}): {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def payload_at(timeline, seq):
    return next(e["payload"] for e in timeline["events"] if e["seq"] == seq)


def handle_v(item, run, timeline):
    if item["kind"] == "task_submitted":
        return "acceptance_frozen", ACCEPTANCE
    evidence = payload_at(timeline, item["event_seq"])  # evidence_ready
    ok = evidence["exit_code"] == 0 and evidence["result"] == run["acceptance"]["private"]["expected"]
    return "verdict", {"verdict": "pass" if ok else "fail", "result": evidence["result"]}


def handle_e(item, run, timeline):
    attempt = run["candidates"]  # acceptance_frozen or verdict_fail: propose the next candidate
    return "candidate_ready", {"attempt": attempt + 1, "candidate": SCRIPTED_CANDIDATES[attempt]}


def handle_runner(item, run, timeline):
    cand = payload_at(timeline, item["event_seq"])["candidate"]  # candidate_ready
    if cand["operation"] == "add":  # trusted fixed runner: only the known "add" operation maps to code
        return "evidence_ready", {"result": cand["a"] + cand["b"], "exit_code": 0}
    return "evidence_ready", {"result": None, "exit_code": 2}


HANDLERS = {"V": handle_v, "E": handle_e, "runner": handle_runner}

# --- code runs ------------------------------------------------------------------------------------------
SCRIPTED_PATCHES = ["patch_bad.diff", "patch_good.diff"]


# Workflow plan text (flywheel-v1), per fixture. Describes what the scripted patches actually change; written in
# public language only: no holdout file names, test names, inputs or expected values.
WF = {
    "textstats": {
        "patches": ["patch_bad.diff", "patch_good.diff"],
        "strategy": ("公开测试覆盖 words、word_count、top_words、average_word_length 的基本用例。"
                     "隐藏测试补充边界用例：撇号属于单词、n<=0 时 top_words 返回空列表、并列词频按字母序排列、"
                     "无单词时平均长度为 0.0。"),
        "criteria": ("判据：所有套件（public 与 holdout）退出码均为 0 且各自至少运行一个测试，即 pass_rule "
                     "'all suites pass'。任一套件失败即判定 fail，并给出 reasons。"),
        "plans": [
            {"hypothesis": "words() 用空格切分，遇到标点和制表符时会把它们并入单词，导致计数错误。",
             "approach": "把 words() 改为用正则 [a-z0-9]+ 取出所有字母数字片段（小写），其余函数保持不变。",
             "verification": "在本地运行公开测试（tests/test_public_words.py），确认 words 与 word_count 的公开用例通过。"},
            {"hypothesis": "上一轮的 words() 把撇号当作分隔符，且 top_words 的并列排序、n<=0 与空文本处理未按规范实现，隐藏套件会失败。",
             "approach": "words() 的字符类加入撇号（[a-z0-9']+）；top_words 在 n<=0 时返回 []，并按（-词频, 词）排序；"
                         "average_word_length 在没有单词时返回 0.0。",
             "verification": "本地运行公开测试；对照 TASK.md 的规范逐条检查并列排序与空文本分支。",
             "changes": "相对第 1 轮：撇号纳入单词字符；top_words 增加 n<=0 分支与按字母序的并列排序；"
                        "average_word_length 增加空文本返回 0.0。原因：第 1 轮公开通过但隐藏套件失败，说明规范中的边界条件未覆盖。"},
        ],
    },
    "durafmt": {
        "patches": ["patch_bad.diff", "patch_good.diff"],
        "strategy": ("公开测试覆盖 humanize、parse_duration、short_clock 的基本用例。"
                     "隐藏测试补充边界用例：零时长与负时长的处理、parse_duration 对格式错误文本抛出 ValueError、"
                     "单位大小写不敏感、时钟格式的小时数不按 24 取模。"),
        "criteria": ("判据：所有套件（public 与 holdout）退出码均为 0 且各自至少运行一个测试，即 pass_rule "
                     "'all suites pass'。任一套件失败即判定 fail，并给出 reasons。"),
        "plans": [
            {"hypothesis": "humanize 会输出为零的单位，parse_duration 只按空格切分，short_clock 没有补零，所以基本用例会出错。",
             "approach": "humanize 只保留非零单位；parse_duration 用正则逐段读取“数字+单位”；short_clock 对分钟和秒补零，"
                         "不足一小时时省略小时。",
             "verification": "在本地运行公开测试（tests/test_public_basics.py），确认三个函数的公开用例通过。"},
            {"hypothesis": "上一轮只处理了常见输入：未校验负数，零时长没有输出，parse_duration 会静默忽略无法识别的内容且区分大小写，隐藏套件会失败。",
             "approach": "新增统一的非负校验并在 humanize 与 short_clock 中使用；humanize 在所有单位为零时输出秒单位的零；"
                         "parse_duration 先去掉首尾空白，逐段严格匹配（忽略大小写），遇到空文本或无法匹配的内容抛出 ValueError。",
             "verification": "本地运行公开测试；对照 TASK.md 的规范逐条检查负数、空文本、大小写和大小时数的分支。",
             "changes": "相对第 1 轮：增加非负校验；humanize 增加全零分支；parse_duration 改为严格逐段解析并忽略大小写，"
                        "无法识别的内容抛出 ValueError。原因：第 1 轮公开通过但隐藏套件失败，说明规范中的边界条件未覆盖。"},
        ],
    },
}


def wf_cfg(fixture):
    if fixture not in WF:
        raise SystemExit(f"no scripted workflow plan for fixture {fixture!r}")
    return WF[fixture]


def wf_summary(verdict):
    """Public verdict summary for workflow runs: the verdict and its reasons, no hidden content."""
    if verdict["verdict"] == "pass":
        return "验收通过：所有套件退出码为 0 且各自运行了测试（pass_rule: all suites pass）。"
    return ("验收未通过（pass_rule: all suites pass）：" + "；".join(verdict["reasons"] or ["未知原因"])
            + "。请根据公开反馈调整方案。")


def code_v(item, run, timeline):
    import codetask, runner_code
    workflow = bool(run.get("workflow"))
    if item["kind"] == "task_submitted":
        acceptance = codetask.fixture_acceptance(run["code"]["fixture"])
        if workflow:
            cfg = wf_cfg(run["code"]["fixture"])
            acceptance["plan"] = {"strategy": cfg["strategy"], "criteria": cfg["criteria"]}
        return "acceptance_frozen", acceptance
    evidence = payload_at(timeline, item["event_seq"])  # V sees the full evidence
    verdict = runner_code.verdict(evidence)
    if workflow:
        verdict["summary"] = wf_summary(verdict)
    return "verdict", verdict


def code_e(item, run, timeline):
    """Scripted E: checkout, apply the attempt's scripted patch with `git apply`, submit-patch. Never runs tests."""
    import codetask
    attempt = run["candidates"] + 1
    fixture = run["code"]["fixture"]
    patches = WF[fixture]["patches"] if fixture in WF else SCRIPTED_PATCHES
    patch_file = os.path.join(HERE, "fixtures", fixture, "scripted", patches[min(attempt, len(patches)) - 1])
    work = tempfile.mkdtemp(prefix="wb-e-")
    try:
        if run.get("workflow"):
            ensure_e3(item, attempt, timeline, run)
        repo = os.path.join(work, "repo")
        wb("checkout", repo)
        with open(patch_file) as f:
            codetask.git(repo, "apply", "-", stdin=f.read())
        out = wb("submit-patch", repo, "--key", f"item-{item['id']}", "--attempt", str(attempt))
        return None, out  # already submitted
    finally:
        shutil.rmtree(work, ignore_errors=True)


def wf_contract(item):
    """The server's current contract for this E item, or a hard stop: a missing or mismatched contract is never
    silently ignored (no fallback to a hardcoded step)."""
    nxt = wb("next")
    contract, cur = nxt.get("contract"), nxt.get("item")
    if not cur or cur.get("id") != item["id"]:
        raise SystemExit(f"E item {item['id']} is not the next work item (next is {cur and cur.get('id')})")
    if not contract or contract.get("node") is None:
        raise SystemExit(f"E item {item['id']}: no workflow contract from the server; refusing to continue")
    return {**contract, "experience": nxt.get("experience")}


def ensure_e3(item, attempt, timeline, run=None):
    """Workflow E before checkout: E2 (fresh item) -> submit plan_ready, then the server must serve E3 for the same
    item. E3 (resumed item, plan already posted) -> no re-planning. Anything else is an error."""
    contract = wf_contract(item)
    if contract["node"] == "E2":
        sha = wb("record", "experience")["experience_sha256"] if contract.get("experience") else None
        submit_plan(item, attempt, timeline, run, sha)
        contract = wf_contract(item)
    if contract["node"] != "E3":
        raise SystemExit(f"E item {item['id']}: expected contract E3 before checkout, got {contract['node']}")
    print(f"contract E3 sha256={contract['sha256'][:12]} item={item['id']}", file=sys.stderr)


def submit_plan(item, attempt, timeline, run=None, experience_sha256=None):
    """Workflow E: plan_ready for this attempt. Attempt > 1 cites the latest evidence_ready seq and its change."""
    plan = dict(wf_cfg(run["code"]["fixture"] if run else "textstats")["plans"][attempt - 1])
    args = ["submit-plan", "--attempt", str(attempt), "--hypothesis", plan["hypothesis"],
            "--approach", plan["approach"], "--verification", plan["verification"]]
    if attempt > 1:
        seqs = [e["seq"] for e in timeline["events"] if e["kind"] == "evidence_ready"]
        args += ["--changes", plan["changes"], "--evidence-seq", str(seqs[-1])]
    if experience_sha256:
        args += ["--experience-sha256", experience_sha256]
    return wb(*args, "--key", f"item-{item['id']}-plan")


def code_runner(item, run, timeline):
    import runner_code
    if item["kind"] == "supplement_requested":  # rerun the current (latest) candidate on the frozen acceptance
        target = "supplement_evidence"
        cand = [e["payload"] for e in timeline["events"] if e["kind"] == "candidate_ready"][-1]
    else:
        target = "evidence_ready"
        cand = payload_at(timeline, item["event_seq"])  # candidate_ready (runner has read_candidate)
    return target, runner_code.evaluate(run, wb("repo"), cand)


CODE_HANDLERS = {"V": code_v, "E": code_e, "runner": code_runner}


def main(argv):
    if len(argv) != 2 or argv[1] not in HANDLERS:
        raise SystemExit("usage: worker.py V|E|runner")
    role = argv[1]
    if wb("whoami")["role"] != role:
        raise SystemExit(f"token role does not match {role}")
    handled = 0
    for _ in range(MAX_ROUNDS):
        items = wb("inbox")["items"]
        if not items:
            print(handled)
            return 0
        # the human's decision is never scripted: leave both items unacked (no decision, no invented retry patch)
        held = [i for i in items if i["kind"] in HUMAN_ITEMS]
        items = [i for i in items if i["kind"] not in HUMAN_ITEMS]
        if not items:
            for i in held:
                print(f"item {i['id']} ({i['kind']}): 需要人工/真实 agent 处理，脚本客户端不代为决定", file=sys.stderr)
            print(handled)
            return 0
        for item in items:
            if item.get("info"):  # chat: information only, never work
                wb("ack", str(item["id"]))
                continue
            timeline = wb("show", "--timeline")
            run = timeline["run"]
            if run.get("workflow"):  # workflow run: load this step's contract from the server (never hardcoded)
                nxt = wb("next")
                if nxt.get("contract") and nxt["contract"]["node"] is not None:
                    print(f"contract {nxt['contract']['node']} sha256={nxt['contract']['sha256'][:12]}", file=sys.stderr)
            handlers = CODE_HANDLERS if run.get("kind") == "code" else HANDLERS
            target, payload = handlers[role](item, run, timeline)
            if target is not None:
                wb("submit", target, "--json", json.dumps(payload), "--key", f"item-{item['id']}")
            wb("ack", str(item["id"]))
            handled += 1
    raise SystemExit(f"{role} inbox not drained after {MAX_ROUNDS} rounds")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
