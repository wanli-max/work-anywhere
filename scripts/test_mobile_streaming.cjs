const fs = require('fs'), http = require('http'), assert = require('assert');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const threadId = '11111111-1111-1111-1111-111111111111';
  const snapThreadId = '22222222-2222-2222-2222-222222222222';
  const createdThreadId = '33333333-3333-3333-3333-333333333333';
  const html = fs.readFileSync('apps/mobile/index.html', 'utf8');
  const md = fs.readFileSync('apps/mobile/vendor/markdown-it.min.js', 'utf8');
  const sseClients = new Map();
  let historyMessages = [{ id: 'u1', role: 'user', text: 'hello' }];
  let created = false;

  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    if (url.pathname === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(html);
    }
    if (url.pathname === '/assets/markdown-it.min.js') {
      res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8' });
      return res.end(md);
    }
    if (url.pathname === '/api/codex/projects') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({
        provider: 'multi',
        device: '217',
        online: true,
        providers: [
          { id: 'claude', name: 'Claude Code', ready: true },
          { id: 'codex', name: 'Codex', ready: true },
          { id: 'gemini', name: 'Gemini', ready: true },
        ],
        projects: [{
          id: 'p1', provider: 'gemini', name: 'work-anywhere',
          threads: [
            { id: threadId, provider: 'gemini', title: 'Stream test', updated_at: 200, model: 'default', status: { type: 'active' } },
            { id: snapThreadId, provider: 'gemini', title: 'Snapshot test', updated_at: 100, model: 'default', status: { type: 'active' } },
            { id: '44444444-4444-4444-4444-444444444444', provider: 'gemini', title: 'Idle test', updated_at: 50, model: 'default', status: { type: 'idle' } },
            ...(created ? [{ id: createdThreadId, provider: 'gemini', title: '新建实时流测试', updated_at: 300, model: 'default', status: { type: 'idle' } }] : []),
          ],
        }],
      }));
    }
    if (url.pathname === '/api/codex/models') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ models: [{ id: 'default', name: 'Gemini 默认', provider: 'gemini' }] }));
    }
    if (url.pathname === '/api/codex/usage') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ usageByProvider: {} }));
    }
    if (url.pathname === '/api/codex/threads/' + threadId) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ messages: historyMessages, next_cursor: null }));
    }
    if (url.pathname === '/api/codex/threads/' + snapThreadId) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ messages: [{ id: 'u2', role: 'user', text: 'in progress' }], next_cursor: null }));
    }
    if (/^\/api\/codex\/threads\/[^/]+\/turns$/.test(url.pathname) && req.method === 'POST') {
      res.writeHead(202, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ job_id: 'cccccccccccccccccccccccccccccccc', status: 'waiting' }));
    }
    if (url.pathname === '/api/codex/jobs/cccccccccccccccccccccccccccccccc') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ id: 'cccccccccccccccccccccccccccccccc', thread_id: snapThreadId, status: 'delivered', events: [], next: 0 }));
    }
    if (url.pathname === '/api/codex/projects/p1/threads' && req.method === 'POST') {
      // 新建会话: the session is created empty under its name.
      created = true;
      res.writeHead(201, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ thread_id: createdThreadId, title: '新建实时流测试', status: 'idle' }));
    }
    if (url.pathname === '/api/codex/threads/' + createdThreadId) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ messages: [], next_cursor: null }));
    }
    if (url.pathname === '/api/codex/jobs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      return res.end(JSON.stringify({ id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', thread_id: createdThreadId, status: 'running', events: [], next: 0 }));
    }
    if (url.pathname === '/api/codex/events') {
      const tid = url.searchParams.get('thread') || '';
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', 'Connection': 'keep-alive' });
      res.write('event: ready\ndata: {}\n\n');
      if (tid === snapThreadId) {
        res.write('event: stream\ndata: ' + JSON.stringify({
          op: 'snapshot', thread_id: snapThreadId,
          messages: [{ id: 'snap-1', role: 'assistant', phase: '', text: 'Already streaming...', streaming: true }],
        }) + '\n\n');
      }
      sseClients.set(tid, res);
      req.on('close', () => { if (sseClients.get(tid) === res) sseClients.delete(tid); });
      return;
    }
    res.writeHead(404);
    res.end('{}');
  });

  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const browser = await chromium.launch({ ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}), headless: true });

  function pushSSE(tid, event, payload) {
    const res = sseClients.get(tid);
    assert(res, 'missing SSE client for ' + tid);
    res.write(`event: ${event}\ndata: ${JSON.stringify(payload)}\n\n`);
  }

  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => localStorage.setItem('workanywhere-provider', 'gemini'));

    await page.goto(`http://127.0.0.1:${port}/`);
    // Closed project accordion lazily defers rendering its thread buttons until opened.
    await page.waitForSelector('.project summary');
    assert.equal(await page.locator('.project .thread').count(), 0, 'closed project should lazily defer thread buttons');
    await page.locator('.project summary').click();
    // Running threads are listed only under "正在运行", not again inside their project group.
    assert.deepEqual(await page.locator('.project .thread-title').allTextContents(), ['Idle test']);
    await page.locator('#runningTasks .thread').filter({ hasText: 'Stream test' }).click();
    await page.waitForFunction(() => document.querySelectorAll('#messages .bubble').length === 1);
    // Tag the sidebar thread button to verify clicking another thread toggles .active in-place without rebuilding sidebar.
    await page.evaluate(() => { document.querySelector('.project .thread')._sidebarKeep = 'kept'; });
    // Wait for SSE client connection for threadId.
    const start = Date.now();
    while (!sseClients.has(threadId) && Date.now() - start < 3000) await new Promise(r => setTimeout(r, 20));
    assert(sseClients.has(threadId), 'SSE did not connect for thread');

    // Add a live status placeholder to verify it clears on first delta.
    await page.evaluate(() => {
      const n = bubble('system', '正在送达 Gemini…', $('live'));
      n.dataset.liveStatus = '1';
    });

    // Stream token deltas progressively and verify in-place DOM updates.
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job1:step:2', role: 'assistant', phase: '', delta: '第一段' });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:step:2"]');
      return n && n.classList.contains('streaming') && n.querySelector('.message-body').textContent.includes('第一段');
    });
    assert.equal(await page.locator('#live [data-live-status="1"]').count(), 0, 'live status should clear on stream');

    // Tag the DOM element to ensure subsequent deltas mutate it in-place rather than replacing it.
    await page.evaluate(() => { document.querySelector('[data-message-id="job1:step:2"]')._sameNodeMarker = 'kept'; });
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job1:step:2', role: 'assistant', phase: '', delta: '，继续**流式输出**\n\n第二段' });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:step:2"]');
      return n && n.querySelector('.md-stable strong')?.textContent === '流式输出'
        && n.querySelector('.md-tail')?.textContent.includes('第二段');
    });
    assert.equal(await page.evaluate(() => document.querySelector('[data-message-id="job1:step:2"]')._sameNodeMarker), 'kept', 'streaming bubble should update in-place');

    // Verify split-tail incremental markdown: completed first paragraph in .md-stable is NOT rebuilt while paragraph 2 streams!
    await page.evaluate(() => { document.querySelector('[data-message-id="job1:step:2"] .md-stable p')._stableParaMarker = 'untouched'; });
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job1:step:2', role: 'assistant', phase: '', delta: '增量更新中' });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:step:2"]');
      return n && n.querySelector('.md-tail')?.textContent.includes('增量更新中');
    });
    assert.equal(await page.evaluate(() => document.querySelector('[data-message-id="job1:step:2"] .md-stable p')._stableParaMarker), 'untouched', 'completed paragraph must not be destroyed during tail streaming');

    // Stream live command output and direct local-tailer messages over SSE.
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job1:cmd:1', role: 'command', phase: 'command', delta: '$ pytest -q\n' });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:cmd:1"]');
      return n && n.classList.contains('command') && n.classList.contains('streaming') && n.textContent.includes('$ pytest -q');
    });
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job1:cmd:1', role: 'command', phase: 'command', delta: '12 passed' });
    await page.waitForFunction(() => document.querySelector('[data-message-id="job1:cmd:1"]')?.textContent.includes('12 passed'));
    pushSSE(threadId, 'stream', { op: 'done', thread_id: threadId, id: 'job1:cmd:1', final_id: 'job1:cmd:1', role: 'command', phase: 'command', text: '$ pytest -q\n12 passed' });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:cmd:1"]');
      return n && n.classList.contains('command') && !n.classList.contains('streaming');
    });
    pushSSE(threadId, 'stream', { op: 'message', thread_id: threadId, id: 'local-tail-u', role: 'user', phase: '', text: '从本地终端继续提问' });
    await page.waitForFunction(() => document.querySelector('[data-message-id="local-tail-u"]')?.classList.contains('user'));

    // Finish stream: removes .streaming, attaches copy button.
    const finalText = '第一段，继续**流式输出**\n\n第二段增量更新中';
    pushSSE(threadId, 'stream', { op: 'done', thread_id: threadId, id: 'job1:step:2', final_id: 'job1:step:2', phase: 'final_answer', text: finalText });
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="job1:step:2"]');
      return n && !n.classList.contains('streaming') && !!n.querySelector('.copy-message');
    });

    // Reconcile when native history arrives with a different native ID (e.g., Codex rollout line ID): zero duplicates!
    historyMessages = [
      { id: 'u1', role: 'user', text: 'hello' },
      { id: 'native-rollout:line:42', role: 'assistant', phase: 'final_answer', text: finalText },
      { id: 'job1:end', role: 'system', phase: 'turn_completed', text: '本轮已完成' },
    ];
    pushSSE(threadId, 'changes', { history: true });
    await page.waitForFunction(() => !!document.querySelector('[data-message-id="native-rollout:line:42"]'));
    assert.equal(await page.locator('#messages .bubble.assistant').count(), 1, 'reconciled history must not duplicate streamed bubble');
    assert.equal(await page.evaluate(() => document.querySelector('[data-message-id="native-rollout:line:42"]')._sameNodeMarker), 'kept', 'reconciliation should rebind existing bubble in-place');

    // Verify background loadProjects(true) does NOT tear down #providerSwitch or #modelSelect DOM nodes.
    await page.evaluate(() => {
      document.querySelector('#providerSwitch button')._keepBtn = 'ok';
      document.querySelector('#modelSelect option')._keepOpt = 'ok';
    });
    await page.evaluate(() => loadProjects(true));
    assert.equal(await page.evaluate(() => document.querySelector('#providerSwitch button')._keepBtn), 'ok', 'provider switch rebuilt unnecessarily');
    assert.equal(await page.evaluate(() => document.querySelector('#modelSelect option')._keepOpt), 'ok', 'model select rebuilt unnecessarily');

    // Verify smart scroll lock & jump-to-bottom button while streaming into a tall history.
    await page.evaluate(() => {
      for (let i = 0; i < 20; i++) bubble('assistant', 'Long history filler line ' + i + '\n\nMore text to ensure vertical scrolling overflow.', $('messages'), 'fill-' + i);
      scrollToBottom(false);
    });
    await page.waitForTimeout(50);
    await page.evaluate(() => {
      const vp = $('history');
      vp.scrollTop = 0;
      vp.dispatchEvent(new Event('scroll'));
    });
    await page.waitForFunction(() => !document.querySelector('#jumpBottom').classList.contains('hidden'));
    pushSSE(threadId, 'stream', { op: 'delta', thread_id: threadId, id: 'job2:step:1', role: 'assistant', phase: '', delta: '后台继续输出但不要强行拉回底部' });
    await page.waitForFunction(() => document.querySelector('[data-message-id="job2:step:1"]')?.textContent.includes('后台继续输出'));
    assert.equal(await page.evaluate(() => $('history').scrollTop), 0, 'streaming must not yank user scroll back to bottom');
    await page.click('#jumpBottom');
    await page.waitForFunction(() => {
      const vp = $('history');
      return vp.scrollHeight - vp.scrollTop - vp.clientHeight < 10 && document.querySelector('#jumpBottom').classList.contains('hidden');
    });

    // Open second thread mid-stream and verify snapshot catchup works immediately & sidebar was NOT rebuilt.
    await page.locator('#back').click();
    await page.locator('#runningTasks .thread').filter({ hasText: 'Snapshot test' }).click();
    await page.waitForFunction(() => {
      const n = document.querySelector('[data-message-id="snap-1"]');
      return n && n.classList.contains('streaming') && n._rawText === 'Already streaming...';
    });
    assert.equal(await page.evaluate(() => document.querySelector('.project .thread')._sidebarKeep), 'kept', 'switching threads should highlight in-place without rebuilding sidebar');

    // Ctrl+Enter sends straight away on the CLI workspace: no confirmation dialog.
    await page.fill('#reply', 'Shortcut submit test');
    await page.locator('#reply').press('Control+Enter');
    await page.waitForFunction(() => [...document.querySelectorAll('#messages .bubble.user')].some(n => n.textContent.includes('Shortcut submit test')));
    assert.equal(await page.evaluate(() => document.querySelector('#confirmDialog').open), false, 'no confirmation dialog on the CLI workspace');
    assert.equal(await page.inputValue('#reply'), '');

    // Verify newly created thread immediately subscribes SSE to returned thread_id and displays live deltas.
    await page.locator('#back').click();
    await page.locator('#newButton').click();
    await page.fill('#newTitle', '新建实时流测试');
    await page.click('#newReview');
    const newStart = Date.now();
    while (!sseClients.has(createdThreadId) && Date.now() - newStart < 3000) await new Promise(r => setTimeout(r, 20));
    assert(sseClients.has(createdThreadId), 'new thread must immediately subscribe SSE to returned thread_id');
    // The new session is idle (nothing runs until its first message), and since 7aed174 an idle session's stream is drawn as
    // finished, so a delta must not race the session's first history read, which redraws the conversation.
    await page.waitForFunction(id => selectedThread?.id === id && !historyBusy, createdThreadId);
    pushSSE(createdThreadId, 'stream', { op: 'delta', thread_id: createdThreadId, id: 'new-msg-1', role: 'assistant', phase: '', delta: '首屏即时流式输出' });
    await page.waitForFunction(() => document.querySelector('[data-message-id="new-msg-1"]')?.textContent.includes('首屏即时流式输出'));

    assert.deepEqual(errors, []);
    console.log('PASS: paced streaming, split-tail markdown stability, scroll lock & jump button, no redundant DOM rebuilds, zero-duplicate reconciliation, reconnect snapshot, shortcuts');
  } finally {
    await browser.close();
    for (const res of sseClients.values()) res.end();
    server.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
