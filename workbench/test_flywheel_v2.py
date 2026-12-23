"""flywheel-v2 durable behaviour tests (drawn from V's round-1 acceptance suite). stdlib only; no docker, no network.

Kept out on purpose (they would break legitimate later rounds):
- frozen sha256 tables for test files, tests_ui and the dashboard (they change in later rounds);
- tests that re-run other test modules in subprocesses (the full suite runs them once anyway);
- duplication of test_workflow.py's validate_contract unit matrix (only the durable invariants stay here).
"""
import hashlib, json, os, re, shutil, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codetask, workbench
from workbench import Ledger, WBError, load_workflow

WF = workbench.WORKFLOW_DIR
HEADINGS = workbench.CONTRACT_HEADINGS
TEMPLATE_IDS = ("E1", "E2", "E3", "E4", "E5", "V1", "V2", "V3", "V4", "V5", "H")
# sha256 of the v1 registry and its five contracts: their content is frozen by existing runs
V1_FILES = {
    "workflow/flywheel-v1.json": "3fa02a6c01cdbe98ccfb8ca4da68b70b1f4ceff90b0b14ee99acc611edb3447d",
    "workflow/contracts/E2-plan.md": "c93b92b885197b9ad7b112e57c46944ff5a2d2b15946758349bbb11c399cbd8f",
    "workflow/contracts/E3-candidate.md": "b954534dfadf57c5f6554d2251ba6afa6fb3707595cc8b4a41ace230884ee880",
    "workflow/contracts/V2-freeze.md": "5359d26a5039fe3201595a94712463eeee11b71ecaf698117b0961dd6a1c3077",
    "workflow/contracts/V3-runner.md": "571ecab6b9a92e41c55e8e172c2781ce5baea7825be23472dfa719a2220cc640",
    "workflow/contracts/V4-verdict.md": "f26606afeddb2352b03f6e986849503a51ef240568954606940243b8c888571c",
}


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def template(node):
    return read(WF, "contracts", "v2", node + ".md")


def sections(markdown):
    """[(level-2 heading text, body)] in document order."""
    out = []
    for line in markdown.split("\n"):
        m = re.match(r"^##[ \t]+(.*?)[ \t]*#*[ \t\r]*$", line)
        if m:
            out.append((m.group(1), []))
        elif out:
            out[-1][1].append(line)
    return [(name, "\n".join(body)) for name, body in out]


def section(node, name):
    return dict(sections(template(node))).get(name, "")


def has_token(text, token):
    return re.search(r"(?<![A-Za-z0-9_])" + token + r"(?![A-Za-z0-9_])", text) is not None


def join(head, secs):
    return "\n".join([head] + [f"## {n}\n{b}" for n, b in secs])


def document(order=HEADINGS, bodies=None):
    """A synthetic template with the seven sections in a given order."""
    bodies = bodies or {}
    body = "\n示例内容：下一节点 V2，事件 acceptance_frozen。\n"
    return join("# 示例模板\n", [[n, bodies.get(n, body)] for n in order])


class RegistryTests(unittest.TestCase):
    def test_v2_registry_matches_v1_graph_with_own_templates(self):
        self.assertIn("flywheel-v2", workbench.WORKFLOWS)
        self.assertIn("flywheel-v1", workbench.WORKFLOWS)
        v1 = json.loads(read(WF, "flywheel-v1.json"))
        v2 = json.loads(read(WF, "flywheel-v2.json"))
        self.assertEqual((v2["id"], v2["version"]), ("flywheel-v2", 2))
        self.assertEqual(sorted(n["id"] for n in v2["nodes"]), sorted(n["id"] for n in v1["nodes"]))
        edges = lambda reg: sorted((e["from"], e["to"], e.get("label")) for e in reg["edges"])
        self.assertEqual(edges(v2), edges(v1))
        nodes = {n["id"]: n for n in v2["nodes"]}
        for node in TEMPLATE_IDS:
            self.assertEqual(nodes[node]["contract"], f"contracts/v2/{node}.md", node)
        self.assertIsNone(nodes["X"]["contract"])
        self.assertIs(nodes["V5"]["implemented"], False)
        wf = load_workflow("flywheel-v2")
        self.assertEqual(wf["version"], 2)
        self.assertEqual(set(wf["contracts"]), {f"contracts/v2/{n}.md" for n in TEMPLATE_IDS})
        self.assertEqual(len({template(n) for n in TEMPLATE_IDS}), len(TEMPLATE_IDS))  # templates are distinct

    def test_every_template_has_the_seven_sections_in_order_and_non_empty(self):
        for node in TEMPLATE_IDS:
            with self.subTest(node=node):
                found = [(n, b) for n, b in sections(template(node)) if n in HEADINGS]
                self.assertEqual([n for n, _ in found], list(HEADINGS))
                for name, body in found:
                    self.assertTrue(body.strip(), f"{node}: {name} is empty")
                self.assertEqual(workbench.validate_contract(template(node)), [])

    def test_handover_follows_the_edges_and_the_server_events(self):
        rules = {"E1": (("E2",), ()), "E2": (("E3",), ("plan_ready",)),
                 "E3": (("V3",), ("candidate_ready",)), "E4": (("E5",), ()),
                 "E5": (("E2",), ()), "V1": (("V2",), ()),
                 "V2": (("E2", "E1"), ("acceptance_frozen",)), "V3": (("V4",), ("evidence_ready",)),
                 "V4": (("E4", "E2", "H", "V5"), ("verdict_fail", "awaiting_decision")),
                 "V5": (("X", "V1"), ()), "H": (("E2",), ("decision_rejected", "adopted", "rejected"))}
        for node, (targets, events) in rules.items():
            with self.subTest(node=node):
                text = section(node, "交接")
                self.assertTrue(any(has_token(text, t) for t in targets), f"{node}: {targets} not in {text!r}")
                if events:
                    self.assertTrue(any(has_token(text, e) for e in events), f"{node}: {events} not in {text!r}")

    def test_v1_files_are_unchanged(self):
        for rel, digest in V1_FILES.items():
            with self.subTest(file=rel):
                self.assertEqual(hashlib.sha256(read(HERE, rel).encode()).hexdigest(), digest)
        self.assertEqual(load_workflow("flywheel-v1")["sha256"],
                         "a443bd5e643957df31c6db955247e2a27f49d7d192ad3c3e96a884bf7cfb429f")


class ValidationTests(unittest.TestCase):
    def check(self, markdown, *names):
        problems = workbench.validate_contract(markdown)
        self.assertIsInstance(problems, list)
        self.assertTrue(problems, "invalid template reported as valid")
        self.assertTrue(all(isinstance(p, str) and p for p in problems))
        self.assertTrue(any(n in p for p in problems for n in names), f"{names} not named in {problems}")

    def test_valid_document(self):
        self.assertEqual(workbench.validate_contract(document()), [])

    def test_missing_heading_and_empty_section_and_wrong_order(self):
        self.check(document([h for h in HEADINGS if h != "完成标准"]), "完成标准")
        self.check(document(bodies={"禁止事项": "  \n\t\n  "}), "禁止事项")
        order = list(HEADINGS)
        order[1], order[2] = order[2], order[1]
        self.check(document(order), "输入", "必须产出")

    def test_wrong_level_or_inline_heading_counts_as_missing(self):
        for repl in ("### 完成\n", "完成标准\n", "# 完成\n"):
            with self.subTest(repl=repl):
                self.check(document().replace("## 完成标准\n", repl, 1), "完成标准")

    def test_load_workflow_rejects_an_invalid_template_and_names_its_path(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        copy = os.path.join(tmp.name, "workflow")
        shutil.copytree(WF, copy)
        old = workbench.WORKFLOW_DIR
        self.addCleanup(setattr, workbench, "WORKFLOW_DIR", old)
        workbench.WORKFLOW_DIR = copy
        load_workflow("flywheel-v2")
        with open(os.path.join(copy, "contracts", "v2", "E2.md"), "w", encoding="utf-8") as f:
            f.write("# 空模板\n")
        with self.assertRaises(WBError) as ctx:
            load_workflow("flywheel-v2")
        self.assertEqual(ctx.exception.code, 500)
        self.assertIn("contracts/v2/E2.md", str(ctx.exception))
        self.assertEqual(load_workflow("flywheel-v1")["version"], 1)  # v1 stays loadable


class TemplateFacts(unittest.TestCase):
    def test_templates_name_the_server_events_and_payload_fields(self):
        needed = {"E2": ("plan_ready", "hypothesis", "approach", "verification", "changes", "evidence_seq"),
                  "E3": ("candidate_ready",), "V2": ("acceptance_frozen", "strategy", "criteria"),
                  "V3": ("evidence_ready",), "V4": ("verdict", "summary")}
        for node, words in needed.items():
            text = template(node).replace("evidence-seq", "evidence_seq")
            for word in words:
                with self.subTest(node=node, word=word):
                    self.assertIn(word, text)

    def test_e_templates_do_not_ask_to_read_hidden_tests(self):
        ask = re.compile(r"(读取|阅读|查看|打开|read)[^。；\n]{0,12}?(holdout|private|私有测试|隐藏测试)", re.I)
        allowed = re.compile(r"不|禁|勿|无法|没有|计数|数量|看不到|仅数量|只能", re.I)
        for node in ("E1", "E2", "E3", "E4", "E5"):
            for name in ("目的", "输入", "必须产出", "完成标准"):
                for sentence in re.split("[。；\n]", section(node, name)):
                    if not allowed.search(sentence):
                        self.assertIsNone(ask.search(sentence), f"{node}: {sentence}")


class RunTests(unittest.TestCase):
    def setUp(self):
        import runner_code
        real = runner_code.docker_available
        runner_code.docker_available = lambda *a, **k: False
        self.addCleanup(setattr, runner_code, "docker_available", real)
        # candidates are the fixture's fixed patches; the ledger does not run git apply --check here
        self.addCleanup(setattr, codetask, "check_patch_applies", codetask.check_patch_applies)
        codetask.check_patch_applies = lambda *a, **k: None
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.L = Ledger(os.path.join(self.tmp.name, "v2.sqlite"))
        self.addCleanup(self.L.close)

    def start(self, workflow="flywheel-v2", gate=None, max_candidates=3):
        self.tok = self.L.create(None, max_candidates, "code", "textstats", workflow=workflow,
                                 human_gate=gate)["tokens"]

    def node(self, role):
        contract = self.L.next(self.tok[role]).get("contract")
        return None if contract is None else contract["node"]

    def put(self, role, target, payload, key):
        return self.L.transition(self.tok[role], target, payload, key)

    def freeze(self):
        self.put("V", "acceptance_frozen", {**codetask.fixture_acceptance("textstats"),
                 "plan": {"strategy": "s", "criteria": "c"}}, "f")

    def attempt(self, n, verdict):
        plan = {"attempt": n, "plan": {"hypothesis": "h", "approach": "a", "verification": "v"}}
        if n > 1:
            plan["plan"]["changes"] = "c"
            plan["evidence_seq"] = self.evidence_seq
        self.put("E", "plan_ready", plan, f"p{n}")
        self.assertEqual(self.node("E"), "E3")
        patch = read(HERE, "fixtures", "textstats", "scripted", ("patch_bad.diff", "patch_good.diff")[n - 1])
        self.sha = codetask.sha256_text(patch)
        self.put("E", "candidate_ready", {"attempt": n, "patch": patch, "sha256": self.sha,
                 "base_sha256": self.L.repo(self.tok["E"])["sha256"]}, f"c{n}")
        self.assertEqual(self.node("runner"), "V3")
        code = 0 if verdict == "pass" else 1
        suite = {"status": "ok", "exit_code": code, "run": 4, "failures": code, "errors": 0}
        self.evidence_seq = self.put("runner", "evidence_ready", {"status": "ok", "candidate_sha256": self.sha,
                                     "attempt": n, "suites": {"public": suite, "holdout": suite}},
                                     f"ev{n}")["event_seq"]
        self.assertEqual(self.node("V"), "V4")
        return self.put("V", "verdict", {"verdict": verdict, "summary": verdict, "reasons": []}, f"vd{n}")["state"]

    def decide(self, decision):
        return self.put("V", "human_decision", {"decision": decision, "human_reply": "人的回答",
                        "reason": "" if decision == "adopt" else "原因", "candidate_sha256": self.sha},
                        f"d-{decision}-{self.sha[:8]}")["state"]

    def assert_no_h(self, *roles):
        for role in roles or ("E", "V", "runner", "human"):
            with self.subTest(role=role):
                self.assertNotEqual(self.node(role), "H")

    def test_next_serves_the_state_nodes_in_order(self):
        self.start()
        first = self.L.next(self.tok["V"])["contract"]
        self.assertEqual((first["workflow"], first["version"], first["node"]), ("flywheel-v2", 2, "V2"))
        self.assertEqual(first["markdown"], template("V2"))
        self.assertEqual(first["sha256"], hashlib.sha256(first["markdown"].encode()).hexdigest())
        self.freeze()
        self.assertEqual(self.node("E"), "E2")
        self.put("E", "plan_ready", {"attempt": 1, "plan": {"hypothesis": "h", "approach": "a",
                                                            "verification": "v"}}, "p1")
        self.assertEqual(self.node("E"), "E3")
        patch = read(HERE, "fixtures", "textstats", "scripted", "patch_good.diff")
        self.sha = codetask.sha256_text(patch)
        self.put("E", "candidate_ready", {"attempt": 1, "patch": patch, "sha256": self.sha,
                 "base_sha256": self.L.repo(self.tok["E"])["sha256"]}, "c1")
        self.assertEqual(self.node("runner"), "V3")
        suite = {"status": "ok", "exit_code": 0, "run": 4, "failures": 0, "errors": 0}
        self.put("runner", "evidence_ready", {"status": "ok", "candidate_sha256": self.sha, "attempt": 1,
                 "suites": {"public": suite, "holdout": suite}}, "ev1")
        self.assertEqual(self.node("V"), "V4")

    def test_gated_v2_run_serves_h_to_v_until_decided(self):
        self.start(gate="v_relay")
        self.freeze()
        self.assertEqual(self.attempt(1, "fail"), "verdict_fail")
        self.assertEqual(self.node("E"), "E2")
        self.assert_no_h()
        self.assertEqual(self.attempt(2, "pass"), "awaiting_decision")
        self.assertEqual(self.node("V"), "H")
        self.assertEqual(self.node("V"), "H")  # still pending: served again
        self.assert_no_h("E", "runner", "human")
        self.assertEqual(self.decide("adopt"), "adopted")
        self.assert_no_h()

    def test_decision_rejected_returns_e_to_e2(self):
        self.start(gate="v_relay")
        self.freeze()
        self.assertEqual(self.attempt(1, "pass"), "awaiting_decision")
        self.assertEqual(self.node("V"), "H")
        self.assertEqual(self.decide("reject"), "decision_rejected")
        self.assertEqual(self.node("E"), "E2")
        self.assert_no_h()
        self.assertEqual(self.attempt(2, "pass"), "awaiting_decision")
        self.assertEqual(self.node("V"), "H")

    def test_cap_used_up_serves_h_then_terminal_rejected(self):
        self.start(gate="v_relay", max_candidates=1)
        self.freeze()
        self.assertEqual(self.attempt(1, "fail"), "awaiting_decision")
        self.assertEqual(self.node("V"), "H")
        self.assertEqual(self.decide("reject"), "rejected")
        self.assert_no_h()

    def test_ungated_v2_run_never_serves_h(self):
        self.start()
        self.freeze()
        self.assertEqual(self.attempt(1, "pass"), "awaiting_decision")
        self.assert_no_h()

    def test_v1_runs_keep_their_nodes_and_never_get_h(self):
        for gate in (None, "v_relay"):
            with self.subTest(gate=gate):
                self.start(workflow="flywheel-v1", gate=gate)
                self.assertEqual(self.node("V"), "V2")
                self.freeze()
                self.assertEqual(self.node("E"), "E2")
                self.assertEqual(self.attempt(1, "pass"), "awaiting_decision")
                for role in ("E", "V", "runner", "human"):
                    self.assertIsNone(self.node(role), role)

    def test_dashboard_projects_v2_like_v1(self):
        """Same nodes, steps, current node and decisions as v1 at every stage; only the contracts differ."""
        views = {}
        for wf in ("flywheel-v1", "flywheel-v2"):
            made = self.L.create(None, 3, "code", "textstats", workflow=wf, human_gate="v_relay")
            self.tok, seen = made["tokens"], []

            def snap():
                d = self.L.dashboard_detail(made["observer_token"], made["run_id"], False)
                w = d["workflow"]
                self.assertNotIn("error", w)
                self.assertEqual((w["id"], w["stale"]), (wf, False))
                seen.append((d["next_owner"], w["current"], [(n["id"], n["implemented"]) for n in w["nodes"]],
                             [{k: s["status"] for k, s in a["steps"].items()} for a in w["attempts"]]))
                return w
            snap()
            self.freeze()
            snap()
            self.attempt(1, "fail")
            snap()
            self.attempt(2, "pass")
            snap()
            self.decide("adopt")
            nodes = {n["id"]: n["contract"] for n in snap()["nodes"]}
            views[wf] = seen
        self.assertEqual(views["flywheel-v1"], views["flywheel-v2"])
        for node in TEMPLATE_IDS:
            self.assertEqual(nodes[node]["path"], f"contracts/v2/{node}.md")
            self.assertTrue(nodes[node]["title"] and nodes[node]["produce"] and nodes[node]["done"], node)
        self.assertIsNone(nodes["X"])

    def test_plain_gated_run_has_no_contract(self):
        self.start(workflow=None, gate="v_relay")
        self.assertNotIn("contract", self.L.next(self.tok["V"]))


if __name__ == "__main__":
    unittest.main()
