const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const tid = '11111111-1111-4111-a111-111111111111';
const job = 'a'.repeat(32);

async function openCodex(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  page.setDefaultTimeout(3000);
  const text = '继续分析';
  const messages = [{ id: 'earlier', role: 'user', text }, { id: 'answer', role: 'assistant', text: '上一轮完成' }];
  const state = { status: 'idle', posts: 0, reads: 0 };
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    localStorage.setItem('workanywhere-provider', 'codex');
    window.EventSource = class extends EventTarget { readyState = 1; close() {} };
    const interval = window.setInterval.bind(window);
    window.setInterval = (fn, ms, ...args) => {
      if (ms === 2500) { window.tickSync = fn; return 0; }
      return interval(fn, ms, ...args);
    };
  });
  await page.route('**/*', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: fs.readFileSync('apps/mobile/index.html') });
    if (path === '/assets/markdown-it.min.js') return route.fulfill({ contentType: 'application/javascript', body: fs.readFileSync('apps/mobile/vendor/markdown-it.min.js') });
    if (path === '/api/codex/projects') return route.fulfill({ json: { provider: 'multi', providers: [{ id: 'codex', ready: true }], projects: [
      { id: 'p', name: 'Project', provider: 'codex', threads: [{ id: tid, title: 'Codex sync', provider: 'codex', status: { type: 'idle' }, updated_at: 100 }] }
    ] } });
    if (path.endsWith('/turns')) {
      assert.equal(req.postDataJSON().text, text); state.posts++; state.status = 'waiting';
      return route.fulfill({ json: { job_id: job, thread_id: tid, status: 'waiting' } });
    }
    if (path.includes('/jobs/')) return route.fulfill({ json: { id: job, thread_id: tid, status: state.status } });
    if (path.includes('/threads/')) {
      state.reads++;
      const queue = state.status === 'waiting' ? [{ id: job, preview: text }] : [];
      return route.fulfill({ json: { messages, next_cursor: null, queued_instructions: queue } });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto('http://workanywhere.test/');
  await page.waitForFunction(() => projects.length);
  await page.evaluate(id => {const found = findThread(id); return openThread(found.project, found.thread);}, tid);
  await page.locator('[data-message-id="answer"]').waitFor();
  return { page, state, messages, text, errors };
}

async function checkDispatch(browser) {
  const {page, state, messages, text, errors} = await openCodex(browser);
  try {
    await page.fill('#reply', text);
    await page.press('#reply', 'Enter');
    await page.locator('#queuedInstructions .queued-instruction').waitFor();
    assert.equal(await page.inputValue('#reply'), '');
    assert.equal(await page.locator('.bubble.user').count(), 1);
    state.status = 'running';
    await page.evaluate(() => window.tickSync());
    await page.locator('#queuedInstructions').waitFor({state:'hidden'});
    await page.waitForFunction(() => document.querySelectorAll('#messages .bubble.user').length === 2);
    const entry = {id: 'native-turn-2', role: 'user', text};
    messages.push(entry);
    await page.evaluate(({tid, entry}) => eventStream.dispatchEvent(new MessageEvent('stream', {
      data: JSON.stringify({op: 'message', thread_id: tid, ...entry})
    })), {tid, entry});
    await page.locator('[data-message-id="native-turn-2"]').waitFor();
    state.status = 'completed';
    await page.evaluate(() => window.tickSync());
    await page.waitForFunction(() => Object.keys(trackedJobs).length === 0 && !historyBusy);
    assert.equal(await page.locator('.bubble.user').count(), 2, 'history and SSE confirm the same submission');
    assert.equal(state.posts, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
}

async function checkHistoryBeforeDispatch(browser) {
  const {page, state, messages, text} = await openCodex(browser);
  try {
    await page.fill('#reply', text); await page.press('#reply', 'Enter');
    await page.locator('#queuedInstructions .queued-instruction').waitFor();
    messages.push({id:'native-before-job', role:'user', text});
    await page.evaluate(() => eventStream.dispatchEvent(new MessageEvent('changes',{data:'{"history":true}'})));
    await page.locator('[data-message-id="native-before-job"]').waitFor();
    state.status='completed';
    await page.evaluate(() => window.tickSync());
    await page.locator('#queuedInstructions').waitFor({state:'hidden'});
    assert.equal(await page.locator('.bubble.user').count(),2);
  } finally { await page.close(); }
}

async function checkExternal(browser) {
  const {page, messages, errors} = await openCodex(browser);
  try {
    await page.waitForFunction(() => !historyBusy && !projectBusy && !dirty.history);
    messages.push({id:'terminal-message', role:'user', text:'来自终端的新消息'});
    // The stream stays connected but misses the change; the project timestamp and status stay the same.
    await page.evaluate(() => {for(let i=0;i<6;i++) window.tickSync();});
    await page.locator('[data-message-id="terminal-message"]').waitFor();
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH || undefined});
  try {
    const results = await Promise.allSettled([checkDispatch(browser), checkExternal(browser), checkHistoryBeforeDispatch(browser)]);
    for (const [index, result] of results.entries()) {
      if (result.status === 'rejected') console.error(['dispatch','external','early history'][index], result.reason);
    }
    assert(results.every(r => r.status === 'fulfilled'));
    console.log('PASS Codex Enter, delayed native history, repeated text, and external messages without a change event');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
