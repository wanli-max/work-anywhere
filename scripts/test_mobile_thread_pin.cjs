const fs = require('fs'), assert = require('assert');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

// Pins are personal and span every visible project, including collapsed groups.
const tid = n => '11111111-1111-4111-8111-' + String(n).padStart(12, '0');
const html = fs.readFileSync('apps/mobile/index.html', 'utf8');
const md = fs.readFileSync('apps/mobile/vendor/markdown-it.min.js', 'utf8');

(async () => {
  const browser = await chromium.launch({...(process.env.CHROME_PATH ? {executablePath: process.env.CHROME_PATH} : {}), headless: true});
  try {
    const mock = {pinned: [], failNext: false, posts: []};
    const now = Math.floor(Date.now() / 1000);
    const makeProjects = () => ({
      provider: 'multi',
      device: 'dev-217',
      providers: [
        {id: 'codex', name: 'Codex', ready: true},
        {id: 'claude', name: 'Claude Code', ready: true},
        {id: 'gemini', name: 'Gemini', ready: true},
      ],
      projects: [
        {
          id: 'p-alpha', name: 'alpha', provider: 'codex', root: '/w/alpha',
          threads: Array.from({length: 10}, (_, i) => ({
            id: tid(i + 1),
            title: 'Alpha session ' + (i + 1),
            provider: 'codex',
            model: 'gpt-5.4',
            status: {type: i === 9 ? 'active' : 'idle'},
            runtime_phase: i === 9 ? 'running' : 'idle',
            updated_at: now - i * 60,
          })),
        },
        {
          id: 'p-beta', name: 'beta', provider: 'codex', root: '/w/beta',
          threads: [
            {id: tid(21), title: 'Beta newest', provider: 'codex', model: 'gpt-5.4', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: now - 10},
            {id: tid(22), title: 'Beta older', provider: 'codex', model: 'gpt-5.4', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: now - 500},
          ],
        },
      ],
      archived_projects: [],
      pinned_threads: [...mock.pinned],
    });

    async function openPage(viewport, hasTouch = false) {
      const ctx = await browser.newContext({viewport, hasTouch, isMobile: hasTouch});
      const page = await ctx.newPage();
      page.setDefaultTimeout(8000);
      const errors = [];
      page.on('pageerror', e => errors.push(e.message));
      await page.addInitScript(() => {
        window.EventSource = class extends EventTarget { close() {} };
        localStorage.setItem('workanywhere-provider', 'codex');
      });
      await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        const path = url.pathname;
        if (path === '/') return route.fulfill({contentType: 'text/html', body: html});
        if (path === '/assets/markdown-it.min.js') return route.fulfill({contentType: 'application/javascript', body: md});
        if (path === '/api/health') return route.fulfill({json: {ok: true, user: 'alice'}});
        if (path === '/api/preferences') return route.fulfill({json: {revision: 1, settings: {theme: 'gemini-light', sendMode: 'fast', runningSend: 'queued', fastDelivery: 'queue'}}});
        if (path === '/api/machines') return route.fulfill({json: {machines: [{id: '217', label: 'dev-217'}]}});
        if (path === '/api/codex/projects') return route.fulfill({json: makeProjects()});
        if (path === '/api/codex/models') return route.fulfill({json: {models: [{id: 'default', name: 'Codex 默认', provider: 'codex'}, {id: 'gpt-5.4', name: 'GPT-5.4', provider: 'codex'}]}});
        if (path === '/api/codex/pin' && route.request().method() === 'POST') {
          const body = route.request().postDataJSON();
          mock.posts.push(body);
          if (mock.failNext) {
            mock.failNext = false;
            return route.fulfill({status: 503, json: {error: '置顶暂时无法保存'}});
          }
          if (body.pinned) {
            if (!mock.pinned.includes(body.thread)) mock.pinned.push(body.thread);
          } else {
            mock.pinned = mock.pinned.filter(k => k !== body.thread);
          }
          return route.fulfill({json: {pinned_threads: [...mock.pinned]}});
        }
        if (path.includes('/api/codex/threads/')) {
          return route.fulfill({json: {messages: [{id: 'm1', role: 'user', text: 'hi'}, {id: 'm2', role: 'assistant', text: 'hello'}], next_cursor: null, queued_instructions: []}});
        }
        return route.fulfill({json: {}});
      });
      await page.goto('https://996.oridock.com/');
      await page.waitForSelector('details.project');
      return {ctx, page, errors};
    }

    const row = n => '.thread-item[data-thread-id="' + tid(n) + '"]';
    const pinnedTitles = page => page.locator('#pinnedTasks .thread-title').allTextContents();
    const settled = page => page.waitForFunction(() => !pendingPin.size);
    const project = (page, name) => page.locator('details.project').filter({
      has: page.locator('.project-name', {hasText: new RegExp('^' + name + '$')}),
    });
    const shot = async (page, name) => {
      if (!process.env.PIN_SHOT_DIR) return;
      fs.mkdirSync(process.env.PIN_SHOT_DIR, {recursive: true});
      await page.screenshot({path: process.env.PIN_SHOT_DIR + '/' + name + '.png', animations: 'disabled'});
    };

    // Pin from an expanded project, the context menu and the conversation header.
    {
      const {ctx, page, errors} = await openPage({width: 1280, height: 720});
      const alpha = project(page, 'alpha'), beta = project(page, 'beta');
      const pins = page.locator('#projects > #pinnedTasks:first-child');
      const toggle = page.locator('#projects .session-list-toggle');
      const search = page.locator('#sessionSearch');
      const original = Array.from({length: 8}, (_, i) => 'Alpha session ' + (i + 1));
      const expected = ['Beta older', 'Alpha session 5', 'Alpha session 10'];
      const rightClick = async target => {
        await target.scrollIntoViewIfNeeded();
        await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
        await target.click({button: 'right'});
        await page.locator('#projectMenu:not(.hidden)').waitFor();
      };
      assert.equal(await pins.count(), 0);
      await alpha.locator('> summary .project-name').click();
      await beta.locator('> summary .project-name').click();
      assert.deepEqual(await alpha.locator('.thread-title').allTextContents(), original);
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest', 'Beta older']);

      await alpha.locator('.show-more').click();
      await alpha.locator(row(10)).hover();
      await alpha.locator(row(10) + ' .thread-pin-btn').click();
      await pins.waitFor();
      await settled(page);
      assert.equal(await page.locator('#projects').evaluate(nav => nav.scrollTop), 0);
      assert.deepEqual(await pinnedTitles(page), ['Alpha session 10']);
      assert.equal(await pins.locator('.thread.executing .thread-pin-badge').count(), 1);
      assert.equal(await pins.locator('.thread-project-name').innerText(), 'alpha');
      assert.equal(await page.locator('#projects ' + row(10)).count(), 1);
      assert.equal(await page.locator('#runningTasks .thread').count(), 0);
      assert.equal(await page.locator('#runningLabel').textContent(), '运行 1');
      assert.deepEqual((await alpha.locator('.thread-title').allTextContents()).slice(0, 8), original);

      await rightClick(alpha.locator(row(5) + ' .thread'));
      assert.equal(await page.locator('#projectMenuItem').innerText(), '置顶会话');
      await page.locator('#projectMenuItem').click();
      await settled(page);
      assert.deepEqual(await pinnedTitles(page), expected.slice(1));
      await beta.locator(row(22) + ' .thread').click();
      await page.waitForSelector('[data-message-id="m2"]');
      assert.equal(await page.locator('#pinThread').getAttribute('aria-pressed'), 'false');
      await page.locator('#pinThread').click();
      await settled(page);
      assert.equal(await page.locator('#pinThread').getAttribute('aria-pressed'), 'true');
      assert.deepEqual(await pinnedTitles(page), expected);
      assert.deepEqual(await pins.locator('.thread-project-name').allTextContents(), ['beta', 'alpha', 'alpha']);
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest']);
      await shot(page, 'pin-desktop');

      // All sessions and filtered search stay flat. Membership and counts include pins once.
      await toggle.click();
      const all = await page.locator('#allSessions .thread-title').allTextContents();
      assert.equal(all.length, 12);
      assert.equal(new Set(all).size, 12);
      assert.deepEqual(all.slice(0, 4), [...expected, 'Alpha session 1']);
      assert.equal(await pins.count(), 0);
      await toggle.click();
      await page.click('#sessionSearchToggle');
      await search.fill('alpha');
      await page.waitForFunction(()=>document.querySelectorAll('#searchResults .thread-title').length===10);
      const matches = await page.locator('#searchResults .thread-title').allTextContents();
      assert.equal(matches.length, 10);
      assert.deepEqual(matches.slice(0, 3), ['Alpha session 5', 'Alpha session 10', 'Alpha session 1']);
      assert.equal(await pins.count(), 0);
      await search.fill('');
      await page.reload();
      await pins.waitFor();
      assert.deepEqual(await pinnedTitles(page), expected);
      assert.equal(await page.locator('details.project[open]').count(), 0);
      await alpha.locator('> summary .project-name').click();
      assert.equal(await alpha.locator('.thread').count(), 8);
      assert.equal(await alpha.locator('.thread.pinned').count(), 0);

      // A failed unpin must restore the middle row at the same position.
      mock.failNext = true;
      await rightClick(pins.locator(row(5) + ' .thread'));
      assert.equal(await page.locator('#projectMenuItem').innerText(), '取消置顶');
      await page.locator('#projectMenuItem').click();
      await page.locator('#archiveFailure:not(.hidden)').waitFor();
      assert.match(await page.locator('#archiveFailure').innerText(), /取消置顶失败/);
      assert.deepEqual(await pinnedTitles(page), expected);
      await pins.locator(row(22) + ' .thread').click();
      await page.waitForFunction(() => document.getElementById('pinThread')?.getAttribute('aria-pressed') === 'true');
      await page.locator('#pinThread').click();
      await settled(page);
      assert.equal(await page.locator('#pinThread').getAttribute('aria-pressed'), 'false');
      await beta.locator('> summary .project-name').click();
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest', 'Beta older']);
      await pins.locator(row(10)).hover();
      await pins.locator(row(10) + ' .thread-pin-btn').click();
      await settled(page);
      assert.deepEqual(await pinnedTitles(page), ['Alpha session 5']);
      assert.equal(await page.locator('#runningTasks .thread-title').innerText(), 'Alpha session 10');
      assert.deepEqual(errors, [], 'zero pageerrors on desktop');
      await ctx.close();
    }

    // A sync can reorder the same keys. Ignore missing and other-device pins.
    {
      mock.pinned = [tid(21), tid(22), tid(99), '218:' + tid(5)];
      const {ctx, page, errors} = await openPage({width: 1280, height: 800});
      const beta = project(page, 'beta');
      assert.deepEqual(await pinnedTitles(page), ['Beta older', 'Beta newest']);
      await beta.locator('> summary .project-name').click();
      assert.equal(await beta.locator('.thread').count(), 0);
      await beta.getByRole('button', {name: '查看已置顶的会话'}).click();
      assert.equal(await page.locator('#pinnedTasks .thread:focus').count(), 1);
      await page.waitForFunction(() => !projectBusy);
      mock.pinned.reverse();
      await page.evaluate(() => loadProjects(true));
      assert.deepEqual(await pinnedTitles(page), ['Beta newest', 'Beta older']);
      mock.pinned = [];
      await page.evaluate(() => loadProjects(true));
      assert.equal(await page.locator('#pinnedTasks').count(), 0);
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest', 'Beta older']);
      assert.deepEqual(errors, []);
      await ctx.close();
    }

    // Touch gestures work in both directions, even when the project is closed.
    {
      mock.pinned = [tid(5)];
      const {ctx, page, errors} = await openPage({width: 390, height: 844}, true);
      const beta = project(page, 'beta'), pins = page.locator('#projects > #pinnedTasks:first-child');
      const cdp = await ctx.newCDPSession(page);
      const touch = (type,x,y) => cdp.send('Input.dispatchTouchEvent', {
        type, touchPoints: type === 'touchEnd' ? [] : [{x,y}],
      });
      const swipe = async (container, label) => {
        const item = container.locator(row(22));
        await item.scrollIntoViewIfNeeded();
        // A pending scroll event closes swipe actions, so let the list settle first.
        await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
        const rect = await item.boundingBox(), x = rect.x + rect.width - 25, y = rect.y + rect.height / 2;
        await touch('touchStart', x, y);
        for (let i = 1; i <= 6; i++) {
          await touch('touchMove', x - i * 16, y);
          await page.waitForTimeout(18);
        }
        await touch('touchEnd');
        const action = item.locator('.thread-swipe');
        assert.equal(await action.innerText(), label);
        // Chromium can suppress a tap immediately following a fling.
        await page.waitForTimeout(600);
        await Promise.all([
          page.waitForResponse(r => new URL(r.url()).pathname === '/api/codex/pin'),
          action.tap(),
        ]);
        await settled(page);
      };
      await beta.locator('> summary .project-name').click();
      await swipe(beta, '置顶');
      assert.deepEqual(await pinnedTitles(page), ['Beta older', 'Alpha session 5']);
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest']);
      await shot(page, 'pin-mobile-list');
      await beta.locator('> summary .project-name').click();
      await swipe(pins, '取消置顶');
      assert.deepEqual(await pinnedTitles(page), ['Alpha session 5']);
      await beta.locator('> summary .project-name').click();
      assert.deepEqual(await beta.locator('.thread-title').allTextContents(), ['Beta newest', 'Beta older']);
      await swipe(beta, '置顶');
      await page.setViewportSize({width: 320, height: 568});
      assert(await pins.evaluate(el => el.scrollWidth <= el.clientWidth));
      await shot(page, 'pin-narrow');
      await pins.locator(row(22) + ' .thread').click();
      await page.waitForSelector('[data-message-id="m2"]');
      assert.equal(await page.locator('#pinThread').isVisible(), true);
      assert.equal(await page.locator('#pinThread').getAttribute('aria-pressed'), 'true');
      await shot(page, 'pin-mobile-chat');
      assert.deepEqual(errors, [], 'zero pageerrors on mobile');
      await ctx.close();
    }

    // Simulate a slow first response arriving after a second thread's pin.
    {
      mock.pinned = [];
      const {page,ctx,errors}=await openPage({width:1280,height:840});
      let release,started;
      const waiting = new Promise(r=>{release=r}),ready = new Promise(r=>{started=r});
      await page.route('**/api/codex/pin*',async route=>{
        const key=route.request().postDataJSON().thread;
        const list=[...mock.pinned,key];mock.pinned=list;
        if(key===tid(3)){started();await waiting}
        return route.fulfill({json:{pinned_threads:list}});
      });
      await page.evaluate(id=>{void setPinned(id,true)},tid(3));
      await ready;
      await page.evaluate(id=>setPinned(id,true),tid(4));
      assert.deepEqual((await pinnedTitles(page)).slice(0,2), ['Alpha session 4','Alpha session 3']);
      release();await settled(page);
      assert.deepEqual((await pinnedTitles(page)).slice(0,2), ['Alpha session 4','Alpha session 3']);
      assert(await page.evaluate(ids=>ids.every(id=>pinnedThreads.has(id)),[tid(3),tid(4)]));
      assert.deepEqual(errors,[]);
      await ctx.close();
    }
    console.log('PASS: thread pinning (cloud sync, global order across projects, search and all sessions, hover/context-menu/header/mobile-swipe, reload persistence, rollback on failure)');
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
