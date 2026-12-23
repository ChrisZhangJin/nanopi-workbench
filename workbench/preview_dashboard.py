#!/usr/bin/env python3
"""Pre-merge dashboard preview: a new ledger in a temporary directory, filled with synthetic runs.

    python3 -B workbench/preview_dashboard.py [--host H] [--port N]

The first stdout line is JSON with the URL and the tokens (valid for this temporary ledger only). SIGINT or SIGTERM
removes the directory and exits 0. No docker or git; no existing ledger or token file is read; nothing is notified."""
import argparse
import ipaddress
import json
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

sys.dont_write_bytecode = True  # the checkout may be read-only; nothing is written outside the temporary directory

import codetask  # noqa: E402
import runner_code  # noqa: E402
import workbench  # noqa: E402

SIGNALS = (signal.SIGINT, signal.SIGTERM)

TASK = """# 合成任务：修复 textstats 的分词与排序

这是**预览用的合成数据**，不是真实运行。说明见 [示例链接](https://example.com/spec)。

| 函数 | 要求 | 空输入 |
|:-----|:----:|-------:|
| `words` | 按非字母数字切分 | `[]` |
| `top_words` | 并列时按**字母序** | `[]` |
| `average_word_length` | 平均长度 | `0.0` |

- 只改 `textstats/`
  - 保持公开接口
  - 只用标准库
- 不改测试

```json
{"input": "Hello, world! Hello.", "n": 2, "strict": true, "extra": null}
```

```python
def words(text):  # expected behaviour
    return re.findall(r"[a-z0-9']+", text.lower())
```

以下 HTML 只应显示为文字：<img src=x onerror="window.__xss=1">
"""

_CASES = [("empty", "", 0), ("one", "word", 1), ("two", "two words", 2), ("tabs", "a\\tb", 2),
          ("lines", "a\\nb\\nc", 3), ("commas", "a,b,c", 3)]
PUBLIC_TEST = ('import unittest\n\nfrom textstats import top_words, word_count, words\n\n\n'
               'class PreviewWordTests(unittest.TestCase):\n'
               + "".join(f'    def test_count_{name}(self):\n        # synthetic case\n'
                         f'        self.assertEqual(word_count("{text}"), {count})\n\n' for name, text, count in _CASES)
               + '    def test_punctuation(self):\n        self.assertEqual(words("Hi, there!"), ["hi", "there"])\n\n'
                 '    def test_top(self):\n        self.assertEqual(top_words("b a b", 1), [("b", 2)])\n')


def scripted(name):
    path = os.path.join(codetask.FIXTURES, "textstats", "scripted", name)
    with open(path, encoding="utf-8") as f:
        return f.read()


class Run:
    """One synthetic gated flywheel-v2 run, driven through the public Ledger methods."""

    def __init__(self, ledger):
        self.L, self.keys = ledger, 0
        made = ledger.create(None, 3, "code", "textstats", workflow="flywheel-v2", human_gate="v_relay")
        self.id, self.tok, self.observer = made["run_id"], made["tokens"], made["observer_token"]
        self.attempt, self.sha, self.evidence_seq = 0, None, None
        self.put("V", "acceptance_frozen", {
            "public": {"files": {"test_preview_words.py": PUBLIC_TEST}},
            "private": codetask.fixture_acceptance("textstats")["private"],
            "pass_rule": "all suites pass",
            "plan": {"strategy": "- 公开测试覆盖**常见输入**\n  - 空串、标点、换行\n- 另有保留用例",
                     "criteria": "| 套件 | 通过条件 |\n|---|---|\n| public | 全部通过 |\n| holdout | 全部通过 |"}})

    def key(self):
        self.keys += 1
        return f"preview-{self.keys}"

    def put(self, role, target, payload):
        return self.L.transition(self.tok[role], target, payload, self.key())["event_seq"]

    def candidate(self, patch):
        self.attempt += 1
        plan = {"hypothesis": f"第 {self.attempt} 轮：分词只按空格切分是主因。",
                "approach": "1. 用正则提取单词\n2. 并列时排序\n   - 先按次数\n   - 再按字母",
                "verification": "运行公开测试：\n\n```python\nassert words('a, b') == ['a', 'b']\n```"}
        payload = {"attempt": self.attempt, "plan": plan}
        if self.attempt > 1:
            plan["changes"] = "根据上一轮反馈调整 `top_words` 的排序与空输入处理。"
            payload["evidence_seq"] = self.evidence_seq
        self.put("E", "plan_ready", payload)
        self.sha = codetask.sha256_text(patch)
        self.put("E", "candidate_ready", {"attempt": self.attempt, "patch": patch, "sha256": self.sha,
                                          "base_sha256": self.L.repo(self.tok["E"])["sha256"]})

    def judge(self, verdict):
        failed = int(verdict == "fail")

        def suite(run):
            return {"status": "ok", "exit_code": failed, "run": run, "failures": failed, "errors": 0, "skipped": 0,
                    "duration_s": 0.4, "timed_out": False, "output_sha256": "ab" * 32, "output_bytes": 120,
                    "output_tail": f"Ran {run} tests in 0.004s\n\n" + ("FAILED (failures=1)" if failed else "OK")}

        self.evidence_seq = self.put("runner", "evidence_ready", {
            "status": "ok", "candidate_sha256": self.sha, "attempt": self.attempt,
            "isolation": {"mode": "synthetic"}, "suites": {"public": suite(8), "holdout": suite(4)}})
        self.put("V", "verdict", {"verdict": verdict, "reasons": ["保留用例未通过（合成理由）"] if failed else [],
                                  "summary": "**未通过**：并列排序仍不正确。" if failed else "**通过**：两套测试均通过。"})

    def decide(self, decision, reason=""):
        self.put("V", "human_decision", {"decision": decision, "reason": reason, "candidate_sha256": self.sha,
                                         "human_reply": "采纳" if decision == "adopt" else "驳回，请补上说明"})

    def say(self, role, text):
        self.L.say(self.tok[role], text, self.key())

    def ticket(self, role, moves=(), **fields):
        made = self.L.create_ticket(self.tok[role], {"source": "experiment", "severity": "medium", **fields},
                                    self.key())
        for who, change in moves:
            self.L.update_ticket(self.tok[who], made["id"], change, self.key())

    def backdate(self, end):
        """Spread the events over the past so the preview shows real-looking durations."""
        with self.L.lock:
            seqs = [r["seq"] for r in self.L.db.execute("SELECT seq FROM events WHERE run_id=? ORDER BY seq",
                                                        (self.id,))]
            at = created = end
            for i, seq in reversed(list(enumerate(seqs))):
                self.L.db.execute("UPDATE events SET at=? WHERE seq=?", (at, seq))
                created, at = at, at - (45 + 37 * (i % 5))
            self.L.db.execute("UPDATE runs SET created=? WHERE id=?", (created, self.id))
            self.L.db.commit()


def populate(ledger):
    good, bad = scripted("patch_good.diff"), scripted("patch_bad.diff")
    now = time.time()

    adopted = Run(ledger)  # rejected by the human once, then adopted
    adopted.candidate(bad)
    adopted.judge("pass")
    adopted.decide("reject", "缺少对空输入的处理说明。\n\n- 请补充\n- 再提交")
    adopted.candidate(good)
    adopted.judge("pass")
    adopted.decide("adopt")
    adopted.backdate(now - 3600)

    retry = Run(ledger)  # two failed attempts, E owes the third plan
    retry.candidate(bad)
    retry.judge("fail")
    retry.say("E", "收到反馈，下一轮调整排序。")
    retry.candidate(good.replace("(-kv[1], kv[0])", "-kv[1]"))
    retry.judge("fail")
    retry.ticket("E", title="并列单词顺序不稳定", body="`top_words` 在并列时顺序不稳定。", owner="E", attempt=2,
                 moves=[("E", {"status": "in_progress", "note": "开始排查"})])
    retry.backdate(now - 600)

    waiting = Run(ledger)  # fail, then pass: waiting for the human
    waiting.say("human", "请优先保证**公开接口**不变。")
    waiting.candidate(bad)
    waiting.judge("fail")
    waiting.candidate(good)
    waiting.say("E", "第二轮已提交，关键改动：\n\n```python\nif n <= 0:\n    return []\n```")
    waiting.judge("pass")
    waiting.ticket("V", title="空输入的平均长度会除零", owner="E", visibility="shared", severity="high", attempt=1,
                   body="复现：\n\n```python\naverage_word_length(\"\")\n```\n\n| 期望 | 实际 |\n|--|--|\n| `0.0` | 异常 |\n\n"
                        "- 影响\n  - 空文档\n  - 纯标点\n\n<img src=x onerror=\"window.__xss=2\">",
                   moves=[("E", {"status": "in_progress", "note": "已定位：缺少**空列表**判断。"}),
                          ("E", {"status": "resolved", "note": "第 2 轮补丁已修复。"})])
    waiting.ticket("V", title="内部备注：复核排序稳定性", owner="V", visibility="v_only", source="review",
                   body="仅 V 可见的合成问题单。\n\n1. 复核并列排序\n2. 记录结论", severity="low",
                   moves=[("V", {"note": "下一次评审时处理。"})])
    waiting.backdate(now - 30)

    return {name: {"run_id": run.id, "observer_token": run.observer}
            for name, run in (("awaiting", waiting), ("retry", retry), ("adopted", adopted))}


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a browser closing early is not worth a traceback
            super().handle_error(request, client_address)


def main():
    parser = argparse.ArgumentParser(description="Serve the dashboard with synthetic data from a temporary ledger.")
    parser.add_argument("--host", default="127.0.0.1", type=ipaddress.IPv4Address, help="IPv4 address to listen on")
    parser.add_argument("--port", default=0, type=int, help="port; 0 lets the system choose")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    # Blocked from here on (threads inherit the mask): a signal stays pending until sigwait, so cleanup always runs.
    for number in SIGNALS:
        signal.signal(number, lambda *_: None)  # not ignored, even when started as a shell background job
    signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)

    for name in ("WB_ADMIN_TOKEN", "WB_LARK_WEBHOOK_URL"):
        os.environ.pop(name, None)
    # This process only: freeze with the static (ast) check, skip the git patch check, use the synthetic task text.
    runner_code.docker_available = lambda *a, **k: False
    codetask.check_patch_applies = lambda *a, **k: None
    load_fixture = codetask.load_fixture
    codetask.load_fixture = lambda name: {**load_fixture(name), "task": TASK}

    try:
        server = Server((str(args.host), args.port), workbench.Handler)
    except OSError as e:
        sys.exit(f"preview: cannot listen on {args.host}:{args.port}: {e}")
    with server, tempfile.TemporaryDirectory(prefix="wb-preview-") as directory:
        admin = secrets.token_urlsafe(24)
        ledger = workbench.Ledger(os.path.join(directory, "preview.sqlite"), admin_token=admin)
        workbench.Handler.ledger, workbench.Handler.admin_token = ledger, admin
        runs = populate(ledger)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        if not args.host.is_loopback:
            print(f"preview: WARNING: listening on {args.host}; tokens travel over plain HTTP, unencrypted",
                  file=sys.stderr, flush=True)
        shown = "127.0.0.1" if args.host.is_unspecified else str(args.host)
        print(json.dumps({"url": f"http://{shown}:{server.server_address[1]}/ui", "admin_token": admin,
                          "runs": runs}), flush=True)
        signal.sigwait(SIGNALS)
        server.shutdown()
        ledger.lock.acquire()  # never released: no request thread touches the database after this
        ledger.close()


if __name__ == "__main__":
    main()
