// Repeatable regression check for the REAL dashboard login path (Playwright, no network, no real tokens, no Lark).
// Covers: open /ui with no token -> login form -> render; logout -> login again; reveal on/off; render targets survive;
// tabs (click, arrow keys, hash, poll, run switch, reload, invalid hash, 390px). Saves /tmp/wb-tabs/<tab>.png at 1400px.
// Plain instructions:
//   1. Start the synthetic server in the background and wait for its tokens file:
//        env -u WB_LARK_WEBHOOK_URL python3 -B tests_ui/serve_synth_dashboard.py > /tmp/ui-synth.json &
//        (writes /tmp/ui-synth-tokens.json, mode 600)
//   2. node tests_ui/dashboard_login_check.js          (exit 0 = every assertion holds, last line 'ALL OK')
//   3. Stop the server (kill) and delete /tmp/ui-synth-tokens.json.
// Unlike dashboard_privacy_check.js this never pre-seeds sessionStorage: the token is typed into #token.
const fs = require('fs');
const { chromium } = require('/root/.npm/_npx/e41f203b7505f1fb/node_modules/playwright');
const T = JSON.parse(fs.readFileSync('/tmp/ui-synth-tokens.json', 'utf8'));
const fails = [];
const check = (name, ok) => { console.log((ok ? 'ok  ' : 'FAIL ') + name); if (!ok) fails.push(name); };
const TARGETS = ['status', 'task', 'flow', 'acceptance', 'attempts', 'lanes', 'timeline'];
const run = T.runs.pass_round;
const visible = (p, sel) => p.evaluate(s => { const e = document.querySelector(s);
  return !!e && !e.classList.contains('hidden') && getComputedStyle(e).display !== 'none'; }, sel);
const errorsShown = p => p.evaluate(() => { const e = document.getElementById('errors');
  return !!e && !e.classList.contains('hidden') && e.textContent.trim() !== ''; });
const targetsExist = p => p.evaluate(ids => ids.filter(i => !document.getElementById(i)), TARGETS);
const headingOk = p => p.evaluate(() => [...document.querySelectorAll('#detail h2')].some(h => h.textContent.includes('任务与交接')));
const rendered = async (p, label) => {
  check(`${label}: no error toast`, !(await errorsShown(p)));
  check(`${label}: #app visible, login card hidden`, (await visible(p, '#app')) && !(await visible(p, '#login')));
  const missing = await targetsExist(p);
  check(`${label}: every render target exists` + (missing.length ? ' (missing ' + missing.join(',') + ')' : ''), missing.length === 0);
  check(`${label}: heading 任务与交接 present`, await headingOk(p));
  check(`${label}: #status non-empty`, await p.evaluate(() => { const e = document.getElementById('status'); return !!e && e.textContent.trim().length > 0; }));
  check(`${label}: #task contains 'Task'`, await p.evaluate(() => { const e = document.getElementById('task'); return !!e && e.textContent.includes('Task'); }));
  check(`${label}: flow select has round options`, await p.evaluate(() => { const s = document.getElementById('flow-attempt'); return !!s && s.options.length > 0; }));
  check(`${label}: #attempts has sections`, await p.evaluate(() => { const e = document.getElementById('attempts'); return !!e && e.querySelectorAll('section').length > 0; }));
};
const TABS = { overview: '概览', task: '任务与验收', rounds: '轮次记录', events: '事件日志' };
const PANEL_OF = { flow: 'overview', task: 'task', acceptance: 'task', lanes: 'rounds', attempts: 'rounds', timeline: 'events' };
// exactly one tab selected, only its panel visible, status card visible, every target still inside its panel
const onTab = async (p, name, label) => {
  const s = await p.evaluate(({ tabs, panelOf }) => ({
    selected: tabs.filter(t => document.getElementById('tab-' + t).getAttribute('aria-selected') === 'true'),
    open: tabs.filter(t => document.getElementById('panel-' + t).getClientRects().length > 0),
    status: document.getElementById('status').getClientRects().length > 0,
    placed: Object.entries(panelOf).every(([id, t]) => !!document.querySelector('#panel-' + t + ' #' + id)),
  }), { tabs: Object.keys(TABS), panelOf: PANEL_OF });
  check(`${label}: only tab ${name} selected and shown, status card visible, targets in place`,
    s.selected.join() === name && s.open.join() === name && s.status && s.placed);
};
const hash = p => p.evaluate(() => location.hash);
const filled = p => p.evaluate(ids => ids.filter(i => !document.getElementById(i).textContent.trim()), TARGETS);
// The attempts panel may be hidden while its content is already rendered.
const waitForRender = p => p.waitForSelector('#attempts section', { state: 'attached', timeout: 8000 });
const login = async p => {
  await p.fill('#token', run.observer); await p.click('#save');
  await waitForRender(p);
  await p.waitForTimeout(600);
};
(async () => {
  const b = await chromium.launch({ headless: true,
    executablePath: '/root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell',
    env: { ...process.env, FONTCONFIG_FILE: '/tmp/wb-fonts/fonts.conf' } });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 900 } });  // fresh context: empty sessionStorage
  const p = await ctx.newPage(); const errs = [], cons = [];
  p.on('pageerror', e => errs.push(e.message));
  p.on('console', m => { if (m.type() === 'error') cons.push(m.text()); });
  await p.goto(T.base + '/ui#run=' + run.run); await p.waitForTimeout(800);
  check('a. empty sessionStorage', (await p.evaluate(() => sessionStorage.getItem('wb_token'))) === null);
  check('a. login card visible, #app hidden', (await visible(p, '#login')) && !(await visible(p, '#app')));
  check('a. password field', (await p.getAttribute('#token', 'type')) === 'password');
  // b/c. first login
  await login(p); await rendered(p, 'b/c. first login');
  // d. logout, then log in AGAIN
  await p.click('#logout'); await p.waitForTimeout(300);
  check('d. after logout: login card visible, #app hidden', (await visible(p, '#login')) && !(await visible(p, '#app')));
  check('d. after logout: token removed', (await p.evaluate(() => sessionStorage.getItem('wb_token'))) === null);
  check('d. after logout: render targets still exist', (await targetsExist(p)).length === 0);
  await login(p); await rendered(p, 'd. re-login');
  // e. reveal on, then off
  await p.click('#reveal'); await p.waitForTimeout(1200); await rendered(p, 'e. reveal on');
  await p.click('#reveal'); await p.waitForTimeout(1200); await rendered(p, 'e. reveal off');
  // Markdown: a code span is atomic; ** inside it is not bold (textContent-based, no HTML injection)
  const md = await p.evaluate(() => { const d = document.createElement('div');
    appendInline(d, '**0 seconds is `"0s"`.** and `a**b**c` <b>x</b>'); return d.innerHTML; });
  check('md: code span with ** stays literal', md.includes('<code>a**b**c</code>'));
  check('md: code inside bold rendered as code', md.includes('<strong>0 seconds is <code>"0s"</code>.</strong>'));
  check('md: untrusted markup escaped', md.includes('&lt;b&gt;x&lt;/b&gt;') && !md.includes('<b>'));
  // g. tabs
  await onTab(p, 'overview', 'g. default');
  check('g. roles and labels', await p.evaluate(tabs => document.querySelectorAll('[role=tablist] [role=tab]').length === 4 &&
    Object.entries(tabs).every(([t, zh]) => { const b = document.getElementById('tab-' + t), q = document.getElementById('panel-' + t);
      return b.textContent === zh && b.getAttribute('aria-controls') === q.id && q.getAttribute('role') === 'tabpanel'; }), TABS));
  for (const name of Object.keys(TABS)) {
    await p.click('#tab-' + name); await onTab(p, name, 'g. click');
    check(`g. ${name}: hash keeps run`, (await hash(p)) === '#run=' + run.run + (name === 'overview' ? '' : '&tab=' + name));
  }
  await p.focus('#tab-events');
  for (const [key, name] of [['ArrowRight', 'overview'], ['ArrowLeft', 'events'], ['ArrowLeft', 'rounds']]) {
    await p.keyboard.press(key); await onTab(p, name, 'g. ' + key);
    check(`g. ${key}: focus follows`, (await p.evaluate(() => document.activeElement.id)) === 'tab-' + name);
  }
  const updated = await p.textContent('#updated');
  await p.waitForFunction(previous => document.getElementById('updated').textContent !== previous,
    updated, { timeout: 9000 });
  await onTab(p, 'rounds', 'g. after poll');
  check('g. all targets filled after poll on a hidden/shown mix', (await filled(p)).length === 0);
  await p.click('#reveal'); await p.waitForTimeout(1200); await onTab(p, 'rounds', 'g. reveal on');
  await p.click('#reveal'); await p.waitForTimeout(1200); await onTab(p, 'rounds', 'g. reveal off');
  check('g. all targets refilled after reveal off', (await filled(p)).length === 0);
  await p.reload(); await waitForRender(p); await onTab(p, 'rounds', 'g. reload');
  await p.click('#lanes .lane-cell:not([disabled])'); await onTab(p, 'overview', 'g. lane cell opens flow');
  // run switch: the observer token sees one run, so switch with the admin token
  await p.evaluate(t => sessionStorage.setItem('wb_token', t), T.admin);
  await p.reload(); await waitForRender(p); await p.click('#tab-events');
  const other = T.runs.fail_planned.run;
  await p.selectOption('#runsel', other); await p.waitForTimeout(1200);
  await onTab(p, 'events', 'g. run switch');
  check('g. run switch: hash has new run and tab', (await hash(p)) === '#run=' + other + '&tab=events');
  await p.reload(); await waitForRender(p);
  check('g. reload after switch keeps run and selector in sync',
    (await p.textContent('#run-id')) === other && (await p.inputValue('#runsel')) === other);
  await p.goto(T.base + '/ui#run=' + other + '&tab=bogus'); await p.reload(); await waitForRender(p);
  await onTab(p, 'overview', 'g. invalid tab');
  check('g. invalid tab: run still parsed', (await p.textContent('#run-id')) === other);
  await p.setViewportSize({ width: 390, height: 800 });
  for (const name of Object.keys(TABS)) {
    await p.click('#tab-' + name);
    const w = await p.evaluate(() => document.documentElement.scrollWidth);
    check(`g. 390px ${name}: no page horizontal overflow (scrollWidth ${w})`, w <= 390);
  }
  fs.mkdirSync('/tmp/wb-tabs', { recursive: true });
  await p.setViewportSize({ width: 1400, height: 900 });
  for (const name of Object.keys(TABS)) {
    await p.click('#tab-' + name); await p.screenshot({ path: `/tmp/wb-tabs/${name}.png`, fullPage: true });
  }
  // f.
  check('f. no page errors' + (errs.length ? ': ' + errs[0] : ''), errs.length === 0);
  check('f. no console.error' + (cons.length ? ': ' + cons[0] : ''), cons.length === 0);
  await ctx.close(); await b.close();
  if (fails.length) { console.log('FAILED: ' + fails.join('; ')); process.exit(1); }
  console.log('ALL OK');
})().catch(e => { console.error('ERR', e.message.slice(0, 400)); process.exit(1); });
