// Human-gate (V relay) states on synthetic runs (Playwright, loopback only, no real tokens, no Lark).
//   1. env -u WB_LARK_WEBHOOK_URL python3 -B tests_ui/serve_synth_dashboard.py > /tmp/ui-synth.json &
//   2. node tests_ui/dashboard_decision_check.js      (exit 0 = every assertion holds, last line 'ALL OK')
//   3. Stop the server (kill) and delete /tmp/ui-synth-tokens.json.
// Screenshots: /tmp/wb-decision/<state>.png
const fs = require('fs');
const { chromium } = require('/root/.npm/_npx/e41f203b7505f1fb/node_modules/playwright');
const T = JSON.parse(fs.readFileSync('/tmp/ui-synth-tokens.json', 'utf8'));
const LABEL = '由 V 转述的人工决定（服务器无法核实是否出自本人）';
const fails = [];
const check = (name, ok) => { console.log((ok ? 'ok   ' : 'FAIL ') + name); if (!ok) fails.push(name); };
const EXPECT = {
  pending: { badge: '待人工决策', status: ['请到 V 的 TUI 中回答采纳或驳回', '当前责任方：人工',
    '第 1 轮已通过：公开测试 运行 3 例，套件通过、隐藏测试 运行 4 例，套件通过'], event: '待人工决策', node: '待人工决策' },
  adopted: { badge: '已采纳', status: ['已被人工采纳'], event: '已采纳', node: '采纳（由 V 转述）', word: '采纳' },
  rejected: { badge: '已驳回', status: ['候选次数已用完'], event: '已驳回', node: '驳回（由 V 转述）', word: '驳回' },
  decision_rejected: { badge: '人工驳回，E 重试', status: ['已退回 E 重试（剩余 2 次）', '当前责任方：E（实现方）'],
    event: '人工驳回，E 重试', node: '驳回（由 V 转述）', word: '驳回' },
};
(async () => {
  const b = await chromium.launch({ headless: true,
    executablePath: '/root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell',
    env: { ...process.env, FONTCONFIG_FILE: '/tmp/wb-fonts/fonts.conf' } });
  fs.mkdirSync('/tmp/wb-decision', { recursive: true });
  const open = async (run, token) => {
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 } });
    const p = await ctx.newPage(); const errs = []; p.on('pageerror', e => errs.push(e.message));
    await p.goto(T.base + '/ui#run=' + run.run);
    await p.evaluate(t => sessionStorage.setItem('wb_token', t), token || run.observer);
    await p.reload(); await p.waitForSelector('#attempts section', { state: 'attached', timeout: 8000 });
    return { ctx, p, errs };
  };
  const txt = (p, sel) => p.evaluate(s => document.querySelector(s)?.textContent || '', sel);
  for (const [name, x] of Object.entries(EXPECT)) {
    const { ctx, p, errs } = await open(T.gated[name]);
    const status = await txt(p, '#status');
    check(`${name}: header badge`, (await txt(p, '#run-state')) === x.badge);
    check(`${name}: run selector name`, (await txt(p, '#runsel option')).endsWith('· ' + x.badge));
    for (const s of x.status) check(`${name}: status has ${s}`, status.includes(s));
    check(`${name}: event log name`, (await txt(p, '#timeline')).includes(x.event));
    await p.screenshot({ path: `/tmp/wb-decision/${name}.png`, fullPage: true });
    check(`${name}: opens on the reviewed round`, await p.inputValue('#flow-attempt') === '1');
    check(`${name}: flow human node`, (await txt(p, '[data-node=human] title')).includes(x.node));
    const flow = await txt(p, '#flow svg');
    check(`${name}: human-reject retry edge only when retried`, flow.includes('人工驳回 → E 重试') === (name === 'decision_rejected'));
    check(`${name}: no live test-failure edge`, (await p.locator('#flow path.retry.live[stroke="#e5484d"]').count()) === 0);
    const boxes = await p.locator('#status .decision, #attempts .decision').allTextContents();
    if (x.word) {
      const reply = name + ' <img src=x onerror="window.__xss=1">';
      check(`${name}: record in status and rounds with label, word, reply`, boxes.length === 2 &&
        boxes.every(s => s.includes(LABEL) && s.includes('· ' + x.word + ' ·') && s.includes(reply)));
      check(`${name}: reason`, name === 'adopted' || boxes.every(s => s.includes('原因：原因-' + name)));
    } else check(`${name}: no decision record`, boxes.length === 0);
    if (name === 'decision_rejected') {
      check('human handoff is live without a failure caption', !flow.includes('未通过 → E 重试') &&
        await p.locator('#flow path.retry.live[stroke="#e99049"]').count() === 1);
      await p.click('[data-node=E4]');
      const det = await txt(p, '.flow-detail');
      check(`${name}: E4 detail is a human rejection`, det.includes('E 收到的人工驳回') && det.includes(LABEL));
      check(`${name}: E4 node does not claim a failure`, !(await txt(p, '[data-node=E4] title')).includes('未通过'));
    }
    check(`${name}: injected markup stays text`, await p.evaluate(() => !window.__xss && !document.querySelector('main img')));
    check(`${name}: not shown as stalled`, !/停滞|stall/i.test(await txt(p, 'body main')) && (await p.locator('.stalled').count()) === 0);
    await p.click('#logout');
    check(`${name}: logout clears records`, (await p.locator('.decision').count()) === 0);
    check(`${name}: no page errors`, errs.length === 0);
    await ctx.close();
  }
  const f = await open(T.runs.fail_pending);
  await f.p.selectOption('#flow-attempt', '1');
  check('V3 shows four tests and nine failures', (await txt(f.p, '[data-node=V3] .st')).includes('隐藏4例失败9处'));
  await f.p.click('[data-node=V3]');
  for (const target of ['#status', '#lanes', '#attempts', '.flow-detail']) {
    const text = await txt(f.p, target);
    check(target + ': 隐藏测试 运行 4 例，失败 9 处', text.includes('隐藏测试 运行 4 例，失败 9 处') && !text.includes('-5/4'));
  }
  check('unknown and skipped cases are not passes', await f.p.evaluate(() => {
    const skipped = suiteText({status: 'ok', exit_code: 0, run: 3, skipped: 1});
    return skipped.includes('跳过 1 例') && !skipped.includes('通过') && suiteText({run: 3}).includes('未知');
  }));
  check('subtest regression: no page errors', !f.errs.length);
  await f.ctx.close();
  const u = await open(T.runs.pass_round);
  const s = await txt(u.p, '#status');
  check('ungated: text unchanged, no entry in Workbench, points to 轮次记录',
    s.includes('审查补丁后在 Workbench 之外决定是否采纳') && s.includes('没有决定入口') && s.includes('轮次记录') && !s.includes('TUI'));
  await u.ctx.close();
  await b.close();
  if (fails.length) { console.log('FAILED: ' + fails.join('; ')); process.exit(1); }
  console.log('ALL OK');
})().catch(e => { console.error('ERR', e.message.slice(0, 400)); process.exit(1); });
