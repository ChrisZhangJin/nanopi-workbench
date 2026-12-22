// Repeatable isolated dashboard privacy/provenance check (Playwright, no network, no real tokens, no Lark).
// Plain instructions:
//   1. Start the synthetic server in the background and wait for its tokens file:
//        python3 -B tests_ui/serve_synth_dashboard.py > /tmp/ui-synth.json &   (writes /tmp/ui-synth-tokens.json, mode 600)
//   2. node tests_ui/dashboard_privacy_check.js        (exit 0 = every assertion holds)
//   3. Stop the server (kill) and delete /tmp/ui-synth-tokens.json.
// Optional: DASH_GUARD_OFF=1 disables the stale-response guard in the page (negative control; expected to FAIL).
const fs = require('fs');
const { chromium } = require('/root/.npm/_npx/e41f203b7505f1fb/node_modules/playwright');
const T = JSON.parse(fs.readFileSync('/tmp/ui-synth-tokens.json', 'utf8'));
const MARK = /test_ties_are_alphabetical|test_holdout_edges/;  // holdout test names (private acceptance)
const fails = [];
const check = (name, ok) => { console.log((ok ? 'ok   ' : 'FAIL ') + name); if (!ok) fails.push(name); };
const launch = () => chromium.launch({ headless: true,
  executablePath: '/root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell',
  env: { ...process.env, FONTCONFIG_FILE: '/tmp/wb-fonts/fonts.conf' } });
// textContent, not innerText: collapsed <details> bodies (private acceptance) are in the DOM but not in innerText
const text = p => p.evaluate(() => document.body.textContent);
const open = async (ctx, run) => {
  const p = await ctx.newPage(); const errs = []; p.on('pageerror', e => errs.push(e.message));
  await p.goto(T.base + '/ui#run=' + run.run);
  await p.evaluate(t => sessionStorage.setItem('wb_token', t), run.observer);
  await p.reload(); await p.waitForTimeout(1000);
  return { p, errs };
};
(async () => {
  const b = await launch();
  // 1. per round: absent -> present (reveal on) -> absent (reveal off); provenance from the synthetic data
  for (const [label, run] of Object.entries(T.runs)) {
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 } });
    const { p, errs } = await open(ctx, run);
    check(`${label}: holdout absent before reveal`, !MARK.test(await text(p)));
    await p.evaluate(() => document.getElementById('reveal').click()); await p.waitForTimeout(1200);
    const onBody = await text(p);
    check(`${label}: holdout present with reveal on (positive control)`, MARK.test(onBody));
    check(`${label}: E plan text shown (hypothesis h / approach a)`, /hypothesis|假设|\bh\b/.test(onBody) && onBody.includes('approach') || onBody.includes('方案'));
    check(`${label}: candidate or evidence shown`, /候选|candidate|证据|evidence/i.test(onBody));
    check(`${label}: verdict shown`, /判定|verdict|结果|通过|未通过/.test(onBody));
    await p.evaluate(() => document.getElementById('reveal').click()); await p.waitForTimeout(800);
    check(`${label}: holdout absent after reveal off`, !MARK.test(await text(p)));
    check(`${label}: no page errors`, errs.length === 0);
    await ctx.close();
  }
  // 2. stale response released after reveal-off is not rendered (held request, same run)
  const run = T.runs.fail_planned;
  const ctx = await b.newContext({ viewport: { width: 1280, height: 900 } });
  const { p, errs } = await open(ctx, run);
  let release; const gate = new Promise(r => { release = r; });
  await p.route('**/ui/runs/**', async route => {
    if (route.request().url().includes('reveal=1')) { await gate; }
    await route.continue();
  });
  await p.evaluate(() => document.getElementById('reveal').click()); await p.waitForTimeout(300);
  await p.evaluate(() => document.getElementById('reveal').click()); await p.waitForTimeout(300);
  release(); await p.waitForTimeout(1500);
  check('stale reveal response released after reveal-off is not rendered', !MARK.test(await text(p)));
  // 3. stale response released after logout is not rendered; token cleared
  let rel2; const gate2 = new Promise(r => { rel2 = r; });
  await p.route('**/ui/runs/**', async route => { if (route.request().url().includes('reveal=1')) await gate2; await route.continue(); });
  await p.evaluate(() => document.getElementById('reveal').click()); await p.waitForTimeout(200);
  await p.click('#logout'); await p.waitForTimeout(200);
  rel2(); await p.waitForTimeout(1200);
  check('stale reveal response released after logout is not rendered', !MARK.test(await text(p)));
  check('token cleared after logout', (await p.evaluate(() => sessionStorage.getItem('wb_token'))) === null);
  check('no page errors (stale path)', errs.length === 0);
  await ctx.close();
  // 4. refresh: a fresh page with no reveal must not show the holdout
  const c2 = await b.newContext({ viewport: { width: 1280, height: 900 } });
  const r2 = await open(c2, run);
  check('after refresh (reveal off) holdout absent', !MARK.test(await text(r2.p)));
  await c2.close();
  await b.close();
  if (fails.length) { console.log('FAILED: ' + fails.join('; ')); process.exit(1); }
  console.log('ALL OK');
})().catch(e => { console.error('ERR', e.message.slice(0, 400)); process.exit(1); });
