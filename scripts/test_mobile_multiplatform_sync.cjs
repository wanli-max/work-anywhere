// End-to-end cross-platform preference sync test (Option B) + fast-send draft safety.
// Uses the real API and on-disk PreferenceStore with independent desktop & mobile browsers.
const {spawn} = require('node:child_process');
const readline = require('node:readline');
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const child = spawn(process.env.PYTHON || 'python3', ['-u', 'scripts/test_user_preferences.py', '--browser-fixture'], {stdio: ['pipe', 'pipe', 'pipe']});
  let stderr = '', browser;
  const contexts = [], errors = [];
  child.stderr.on('data', d => { stderr += d; });
  const waiting = [], received = [];
  readline.createInterface({input: child.stdout}).on('line', line => {
    const data = JSON.parse(line);
    if (waiting.length) waiting.shift()(data);
    else received.push(data);
  });
  const next = () => received.length ? Promise.resolve(received.shift()) : new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(stderr || 'fixture timeout')), 15000);
    waiting.push(data => { clearTimeout(timer); resolve(data); });
  });
  const command = body => { const r = next(); child.stdin.write(JSON.stringify(body) + '\n'); return r; };

  const tid = '33333333-3333-4333-8333-000000000001';
  const machines = [{id: '217', label: 'Linux 217'}, {id: '218', label: 'Desktop 218'}];
  const allTools = [
    {id: 'codex', name: 'Codex', ready: true},
    {id: 'gemini', name: 'Gemini', ready: true},
    {id: 'claude', name: 'Claude Code', ready: true},
  ];
  const projectList = (machine, desktopUi) => ({
    provider: 'multi',
    desktop_ui: desktopUi,
    device: machine,
    machines,
    machine,
    providers: allTools,
    projects: [
      {id: 'p-claude-' + machine, provider: 'claude', name: '设置', root: '/demo/claude', threads: [
        {id: tid, title: '设置', provider: 'claude', model: 'claude-test', permission: 'full', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: 300},
      ]},
      {id: 'p-codex-' + machine, provider: 'codex', name: 'codex-proj', root: '/demo/codex', threads: [
        {id: '33333333-3333-4333-8333-000000000002', title: 'Codex Task', provider: 'codex', model: 'codex-test', permission: 'full', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: 200},
      ]},
      {id: 'p-gemini-' + machine, provider: 'gemini', name: 'gemini-proj', root: '/demo/gemini', threads: [
        {id: '33333333-3333-4333-8333-000000000003', title: 'Gemini Task', provider: 'gemini', model: 'gemini-test', permission: 'full', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: 100},
      ]},
    ],
  });
  const modelsBody = {
    models: [
      {provider: 'codex', id: 'codex-test', name: 'Codex Test', reasoning_efforts: ['low', 'medium', 'high'], default_effort: 'medium'},
      {provider: 'claude', id: 'claude-test', name: 'Claude Test', reasoning_efforts: ['low', 'high', 'max'], default_effort: 'low'},
      {provider: 'gemini', id: 'gemini-test', name: 'Gemini Test'},
    ],
  };

  try {
    const fixture = await next();
    const base = 'http://127.0.0.1:' + fixture.port;
    browser = await chromium.launch({executablePath: process.env.CHROME_PATH || undefined, headless: true});

    async function openDevice(width, {machine = '217', desktopUi = false, legacy = {}, failTurns = false} = {}) {
      const context = await browser.newContext({viewport: {width, height: 900}});
      contexts.push(context);
      await context.addCookies([{name: 'lab-session', value: fixture.sessions.jontyhuang, domain: '127.0.0.1', path: '/'}]);
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      page.on('pageerror', e => errors.push(e.message));
      await page.addInitScript(seed => {
        window.EventSource = class extends EventTarget { close() {} };
        if (!sessionStorage.getItem('mp-sync-seeded')) {
          for (const [k, v] of Object.entries(seed)) localStorage.setItem(k, v);
          sessionStorage.setItem('mp-sync-seeded', '1');
        }
      }, {'workanywhere-machines': JSON.stringify(machines), 'workanywhere-machine': machine, ...legacy});
      // Intercept only bridge data routes; /api/preferences hits the real HTTP server & disk store.
      await page.route('**/api/codex/**', async route => {
        const url = new URL(route.request().url());
        const m = url.searchParams.get('machine') || machine;
        if (url.pathname === '/api/codex/projects') return route.fulfill({json: projectList(m, desktopUi)});
        if (url.pathname === '/api/codex/models') return route.fulfill({json: modelsBody});
        if (url.pathname.startsWith('/api/codex/threads/') && url.pathname.endsWith('/turns')) {
          if (failTurns) {
            await new Promise(r => setTimeout(r, 120));
            return route.fulfill({status: 400, json: {error: 'synthetic turn failure'}});
          }
          return route.fulfill({status: 202, json: {job_id: 'j1', thread_id: tid, status: 'running'}});
        }
        if (url.pathname.startsWith('/api/codex/threads/')) {
          return route.fulfill({json: {messages: [{id: 'm1', role: 'user', text: '发送'}, {id: 'm2', role: 'assistant', text: '设置'}], next_cursor: null}});
        }
        return route.fulfill({json: {}});
      });
      await page.goto(base);
      await saved(page);
      await page.waitForSelector('#providerSwitch button[data-provider="claude"]');
      return {context, page};
    }

    async function saved(page) {
      await page.waitForFunction(() => !!accountPreferencesUser && !preferenceBusy && !Object.keys(pendingPreferences).length);
    }
    async function pressedTools(page) {
      return page.locator('#providerSwitch button[aria-pressed="true"]').evaluateAll(list => list.map(b => b.dataset.provider).sort());
    }
    async function pressedMachines(page) {
      return page.locator('#machineSwitch button[aria-pressed="true"]').evaluateAll(list => list.map(b => b.dataset.machine).sort());
    }

    // 1. Core Bug Fix: Phone enables multi-select and picks all 3 Agents -> Computer (previously single) gets ALL 3!
    const phone = await openDevice(390, {machine: '217', desktopUi: false, legacy: {'workanywhere-provider': 'claude'}});
    const computer = await openDevice(1280, {machine: '217', desktopUi: false, legacy: {'workanywhere-provider': 'codex'}});
    assert.deepEqual(await pressedTools(phone.page), ['claude']);
    assert.deepEqual(await pressedTools(computer.page), ['codex']);

    await phone.page.click('#settingsButton');
    await phone.page.locator('#providerModeOptions input[value="multi"]').check();
    await saved(phone.page);
    await phone.page.click('#settingsClose');
    await phone.page.locator('#providerSwitch button[data-provider="codex"]').click();
    await phone.page.locator('#providerSwitch button[data-provider="gemini"]').click();
    await saved(phone.page);
    assert.deepEqual(await pressedTools(phone.page), ['claude', 'codex', 'gemini']);

    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForFunction(() => accountPreferences?.providerMode === 'multi' && accountPreferences?.selectedAgents?.split(',').length === 3);
    assert.deepEqual(await pressedTools(computer.page), ['claude', 'codex', 'gemini'], 'computer syncs all 3 selected agents from phone');
    await computer.page.reload();
    await saved(computer.page);
    await computer.page.waitForSelector('#providerSwitch button[data-provider="claude"]');
    assert.deepEqual(await pressedTools(computer.page), ['claude', 'codex', 'gemini'], 'computer keeps all 3 agents after reload');

    // Phone unchecks Gemini -> Computer updates to Claude + Codex only.
    await phone.page.locator('#providerSwitch button[data-provider="gemini"]').click();
    await saved(phone.page);
    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForFunction(() => accountPreferences?.selectedAgents === 'claude,codex');
    assert.deepEqual(await pressedTools(computer.page), ['claude', 'codex'], 'computer drops unchecked agent');

    // 2. Permission & Thinking Depth sync across devices.
    await phone.page.evaluate(() => chooseDefaultPermission('ask'));
    await saved(phone.page);
    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForFunction(() => accountPreferences?.defaultPermission === 'ask');
    assert.equal(await computer.page.evaluate(() => currentPermission({provider: 'claude'})), 'ask', 'defaultPermission synced');

    // Select thinking effort 'high' for codex-test on phone -> syncs to computer.
    await phone.page.evaluate(() => {
      const sel = document.getElementById('modelSelect');
      sel.replaceChildren(new Option('Codex Test', 'codex-test'));
      sel.value = 'codex-test';
      selectedThread = {id: 't-codex', provider: 'codex', model: 'codex-test'};
      renderEfforts();
      const eff = document.getElementById('effortSelect');
      eff.value = 'high';
      eff.dispatchEvent(new Event('change'));
    });
    await saved(phone.page);
    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForFunction(() => accountPreferences?.['thinking:codex:codex-test'] === 'high');
    const computerThinking = await computer.page.evaluate(() => thinkingPayload({kind: 'reply', threadId: 'other-thread', provider: 'codex', model: 'codex-test'}));
    assert.deepEqual(computerThinking, {thinking: 'high'}, 'thinking depth synced to computer');

    // 3. Live UI language sync without reload & without corrupting user chat text.
    const compGroup = computer.page.locator('#projects details.project', {hasText: '设置'}).first();
    if (!await compGroup.evaluate(el => el.open)) await compGroup.locator('summary').click();
    await computer.page.locator(`#projects .project .thread[data-thread-id="${tid}"]`).click();
    await computer.page.waitForSelector('[data-message-id="m2"]');
    // Push uiLanguage='en' from phone (via preference queue) -> computer translates LIVE!
    await phone.page.evaluate(() => queuePreference('uiLanguage', 'en'));
    await saved(phone.page);
    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForSelector('html[lang="en"]');
    assert.equal(await computer.page.inputValue('#uiLanguage'), 'en');
    assert.equal(await computer.page.textContent('#settingsTitle'), 'Settings', 'static UI translated live to English');
    assert.match(await computer.page.textContent('#send'), /Send/, 'send button translated live');
    assert.equal(await computer.page.textContent('#threadTitle'), '设置', 'thread title untouched');
    assert.match(await computer.page.innerText('[data-message-id="m1"]'), /发送/, 'user message untouched');
    assert.match(await computer.page.innerText('[data-message-id="m2"]'), /设置/, 'assistant message untouched');
    // Switch back to zh-CN live!
    await phone.page.evaluate(() => queuePreference('uiLanguage', 'zh-CN'));
    await saved(phone.page);
    await computer.page.evaluate(() => syncAccountPreferences());
    await computer.page.waitForSelector('html[lang="zh-CN"]');
    assert.equal(await computer.page.textContent('#settingsTitle'), '设置', 'live restore back to zh-CN');

    // 4. Multi-machine selection sync between two desktop multi-machine browsers (without hijacking CLI phone).
    const desktopA = await openDevice(1280, {machine: '218', desktopUi: true});
    const desktopB = await openDevice(1280, {machine: '218', desktopUi: true});
    assert.deepEqual(await pressedMachines(desktopA.page), ['217', '218']);
    assert.deepEqual(await pressedMachines(desktopB.page), ['217', '218']);
    await desktopA.page.locator('#machineSwitch button[data-machine="218"]').click();
    await saved(desktopA.page);
    await desktopB.page.evaluate(() => syncAccountPreferences());
    await desktopB.page.waitForFunction(() => accountPreferences?.selectedMachines === '217');
    assert.deepEqual(await pressedMachines(desktopB.page), ['217'], 'desktop B synced selectedMachines');
    await desktopA.page.locator('#machineSwitch button[data-machine="218"]').click();
    await saved(desktopA.page);
    await desktopB.page.evaluate(() => syncAccountPreferences());
    await desktopB.page.waitForFunction(() => accountPreferences?.selectedMachines === '217,218');
    assert.deepEqual(await pressedMachines(desktopB.page), ['217', '218'], 'desktop B re-enabled 218');

    // 5. Legacy remote providerMode='multi' WITHOUT selectedAgents must NOT lock a fresh CLI device to 1 agent!
    // Close existing pages so none of them backfills selectedAgents from its local multi-selection.
    for (const dev of [phone, computer, desktopA, desktopB]) await dev.page.close();
    const clearCtx = await browser.newContext();
    contexts.push(clearCtx);
    await clearCtx.addCookies([{name: 'lab-session', value: fixture.sessions.jontyhuang, domain: '127.0.0.1', path: '/'}]);
    const clearResp = await clearCtx.request.post(base + '/api/preferences', {
      headers: {Origin: base},
      data: {settings: {selectedAgents: ''}},
    });
    assert.equal(clearResp.status(), 200);
    const freshCli = await openDevice(1280, {machine: '217', desktopUi: false, legacy: {'workanywhere-provider': 'codex'}});
    assert.deepEqual(await pressedTools(freshCli.page), ['claude', 'codex', 'gemini'], 'remote multi without selectedAgents shows all ready agents');

    // 6. Fast-send failure preserves BOTH failed message and newly typed follow-up draft.
    const draftDev = await openDevice(1280, {machine: '217', desktopUi: false, failTurns: true, legacy: {'workanywhere-provider': 'claude'}});
    const draftGroup = draftDev.page.locator('#projects details.project', {hasText: '设置'}).first();
    if (!await draftGroup.evaluate(el => el.open)) await draftGroup.locator('summary').click();
    await draftDev.page.locator(`#projects .project .thread[data-thread-id="${tid}"]`).click();
    await draftDev.page.waitForSelector('[data-message-id="m2"]');
    await draftDev.page.fill('#reply', 'first failed message');
    await draftDev.page.click('#send');
    await draftDev.page.waitForFunction(() => document.getElementById('reply').value === '');
    await draftDev.page.fill('#reply', 'typed while posting');
    await draftDev.page.waitForFunction(() => !directBusy);
    assert.equal(await draftDev.page.inputValue('#reply'), 'first failed message\ntyped while posting', 'both failed text and new draft preserved');

    // Verify persisted store integrity after reload.
    const persisted = await command({op: 'reload-store'});
    assert.equal(persisted.jontyhuang.settings.providerMode, 'multi');
    assert.equal(persisted.jontyhuang.settings.defaultPermission, 'ask');
    assert.equal(persisted.jontyhuang.settings['thinking:codex:codex-test'], 'high');
    assert.equal(persisted.jontyhuang.settings.selectedMachines, '217,218');
    assert.deepEqual(errors, []);
    console.log('PASS: Option B multi-platform sync (selectedAgents, legacy multi unlock, selectedMachines, defaultPermission, thinking, live uiLanguage) & fast-send draft preservation');
  } finally {
    for (const ctx of contexts) await ctx.close();
    if (browser) await browser.close();
    if (child.exitCode === null) {
      const stopped = new Promise(resolve => child.once('exit', resolve));
      child.stdin.end('{"op":"stop"}\n');
      await stopped;
    }
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
