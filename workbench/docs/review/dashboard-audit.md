# Workbench dashboard audit (live, read-only)

Target: http://${WB_HOST}:34557/ui  Run: e9eb6e86638c (task: fix textstats), state awaiting_decision.

## Evidence limits (read first)
- Correction: an earlier draft said the page had no ring/step numbering. That was wrong; the code builds a dual-ring SVG. Rendering remains unverified.
- The observer token was printed once in a bash tool output while reading the token file. It is not in this audit, the report or any step summary.
- The Playwright MCP browser reset to about:blank after login attempts (click, Enter, reload, run_code); no rendered DOM was observed at 1440x900 or 375x812.
- No screenshot reached the host. browser_take_screenshot reported paths outside allowed roots; run_code screenshot returned base64 only in tool output. docs/review/audit/ is empty.
- Findings below come from (a) the served HTML/JS (/tmp/ui.html, 35 KB) and (b) the GET /ui/runs and /ui/runs/e9eb6e86638c JSON with the observer token (reveal not set). Rendering and layout findings (overlaps, 375px, animation) are UNVERIFIED.

## Findings (by severity)

### Blocker
1. E approach/plan is not recorded for attempt 1. API: candidates[0].plan = null; flow node "E 方案" shows base "未记录" when no plan. User question 3 cannot be answered from the run.
2. Diagram vs reference is UNVERIFIED on screen. Served JS does build a dual-ring SVG (aria-label 'E 演化环与 V 验证环双环工作流图', class flow-svg) with edge-flow animation, so the rings exist in code. Whether E①-E⑤ / V①-V⑤ numbering, shared-exchange centre, pass→human and fail→retry paths render legibly, and whether nodes sit on the rings, cannot be judged without a rendered view.
3. Human decision path is not actionable from the UI: verdict is pass and state is awaiting_decision, but the page shows "交接给人工" only as text in the timeline; no readable "what to decide / what happens next" for the reviewer.

### Major
4. Jargon without explanation: "awaiting_decision", "holdout", "sha256" appear as raw identifiers (source: state class names, evidence table headers "sha256", "holdout"). No definition in the UI.
5. Hash shown raw: candidate sha256 is displayed as a 12-char hex in the detail ("候选 #3 · dff1e6971d70") with no human label of what it identifies.
6. Vague empty/fallback labels: base text "已记录" / "未记录" and "随候选记录" (plan node base when a plan exists) carry no time, actor or output. Source shows "已记录" used for E 任务, E 补丁, V 冻结 nodes.
7. Shared data not traceable from the diagram: timeline events (seq 1-5) carry at, actor, next_owner but the page's node detail does not show seq or timestamp next to the output; candidate is linked by attempt only.
8. Empty sections for this run with no explanation: chat is empty (n=0), verdict reason is null; UI strings "尚无裁决" / "尚无候选记录" exist only as fallbacks.
9. Verdict reason is null and hidden unless "reveal private" is on; the default view gives no reason for pass.
10. Timestamps are stored as unix epoch seconds (e.g. 1797839480.05); formatting in the UI is unverified, and durations (candidate→evidence ~3.9 s, evidence→verdict ~49 s) are not shown anywhere in the data path.

### Minor
11. Mixed English/Chinese labels: "E 任务", "V 冻结", "pass", "fail", "read-only", "reveal private", "start watching" alongside Chinese labels.
12. Evidence table column "status / reason" and "public suite" / "holdout" columns need holdout counts (run 28, failed 0) explained; no unit or meaning given.
13. Acceptance public part lists files and collected count (15) with discovery "docker", but no plain-language statement of what the tests check (only pass_rule "all suites pass").
14. Reveal warning text is English-only ("Reveal is ON — holdout file names, contents and V's private verdict reasons ...").
15. Diagram animation (edge-flow 1.1s infinite) cannot be judged as meaningful from source; prefers-reduced-motion is handled.

## The 5 user questions
1) Task and current state / who acts next: PARTLY. Task text and state awaiting_decision are shown; "next owner" is null and rendered as "交接给人工" text only.
2) Each flywheel step: done / when / by whom / output: PARTLY. Nodes show done/undone and base labels ("已记录"), but when/by whom/output are not shown in the node base; E plan is missing.
3) E approach/plan per attempt: NO. plan = null for attempt 1.
4) V test strategy, acceptance criteria, test cases: PARTLY. Acceptance public files, pass_rule and collected count exist in the data; no strategy text (acceptance.plan = null); test case contents are raw source files.
5) Shared data traceable to step and attempt: PARTLY. Candidate, evidence and verdict carry attempt and seq; the UI links them by attempt, but seq/time are not shown alongside, and the sha256 has no label.

## Not verified (listed for the user)
- Rendered layout at 1440x900 and 375x812, diagram overlaps and edge crossings, node labels on rings, and screenshots. Run browser audit again once the session stays up.
