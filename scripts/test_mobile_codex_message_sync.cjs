const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const tid = '11111111-1111-4111-a111-111111111111';
const job = 'a'.repeat(32);

async function openCodex(browser, width=1280, empty=false) {
  const page = await browser.newPage({ viewport: { width, height: 844 } });
  page.setDefaultTimeout(3000);
  const text = '继续分析';
  const messages = empty ? [] : [{ id: 'earlier', role: 'user', text }, { id: 'answer', role: 'assistant', text: '上一轮完成' }];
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
    if (path === '/api/preferences') return route.fulfill({json:{user:'alice',revision:1,settings:{theme:'gemini-light',sendMode:'fast',runningSend:'queued',fastDelivery:'queue'}}});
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
      const older=new URL(req.url()).searchParams.get('cursor');
      if(older){state.oldReads=(state.oldReads||0)+1;if(state.olderError)return route.fulfill({status:503,json:{error:'synthetic offline'}});if(state.olderHold)await state.olderHold;return route.fulfill({json:{messages:state.olderMessages||[],next_cursor:null,queued_instructions:[]}})}
      const queue = state.status === 'waiting' ? [{ id: job, preview: text }] : [];
      return route.fulfill({ json: { messages, next_cursor: state.nextCursor||null, queued_instructions: queue } });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto('http://workanywhere.test/');
  await page.waitForFunction(() => accountPreferencesUser==='alice' && projects.length);
  await page.evaluate(id => {const found = findThread(id); return openThread(found.project, found.thread);}, tid);
  if (!empty) await page.locator('[data-message-id="answer"]').waitFor();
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
    await page.evaluate(() => { window.tickSync(); window.tickSync(); });
    await page.locator('#queuedInstructions').waitFor({state:'hidden'});
    await page.waitForFunction(() => document.querySelectorAll('#messages .bubble.user').length === 2);
    const entry = {id: 'native-turn-2', role: 'user', text};
    messages.push(entry);
    await page.evaluate(({tid, entry}) => eventStream.dispatchEvent(new MessageEvent('stream', {
      data: JSON.stringify({op: 'message', thread_id: tid, ...entry})
    })), {tid, entry});
    await page.locator('[data-message-id="native-turn-2"]').waitFor();
    state.status = 'completed';
    await page.evaluate(() => { window.tickSync(); window.tickSync(); });
    await page.waitForFunction(() => Object.keys(trackedJobs).length === 0 && !historyBusy);
    assert.equal(await page.locator('.bubble.user').count(), 2, 'history and SSE confirm the same submission');
    assert.equal(state.posts, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
}

async function checkFirstTurnReceipt(browser) {
  const {page, state, messages, text, errors} = await openCodex(browser, 1440, true);
  try {
    const user = id => ({id, role:'user', text});
    const first = tid+':line:11', second = tid+':line:40';
    const sync = async () => {
      await page.waitForFunction(() => !historyBusy && !jobId);
      await page.evaluate(() => loadHistory(false, true));
    };
    const check = async expected => {
      const visible = await page.locator('#messages .bubble.user').evaluateAll(rows => rows.map(row => row.dataset.messageId));
      assert.deepEqual(visible, expected, 'each submitted prompt has exactly one visible receipt');
      assert.deepEqual(await page.evaluate(() => cachedThreadEntry(selectedThread.id).messages.filter(m => m.role==='user').map(m => m.id)), expected);
    };
    await page.fill('#reply', text);
    await page.press('#reply', 'Enter');
    await page.locator('#queuedInstructions .queued-instruction').waitFor();
    state.status = 'running';
    messages.push(user(job+':user'));
    await page.evaluate(() => { window.tickSync(); window.tickSync(); });
    await page.locator('[data-message-id="'+job+':user"]').waitFor();
    await check([job+':user']);
    const original = await page.locator('#messages .bubble.user').elementHandle();
    // The CLI's first history page replaces the bridge's provisional job row.
    messages[0] = user(first);
    await sync();
    await check([first]);
    assert(await original.evaluate((node, id) => node.isConnected && node.dataset.messageId===id, first),
      'keep the original bubble in place while the reply streams');
    await sync();
    await check([first]);
    // An already cached copy from the old UI is retired on the next history read.
    await page.evaluate(({tid,job,text}) => {
      const cached = cachedThreadEntry(tid);
      cached.messages.unshift({id:job+':user',role:'user',text});
      cacheThread(tid,cached);
      bubble('user',text,$('messages'),job+':user');
    }, {tid,job,text});
    await sync();
    await check([first]);
    // A real repeat must survive both receipt handoff and reload.
    const nextJob = 'b'.repeat(32);
    messages.push({id:tid+':line:17', role:'assistant', text:'完成'}, user(nextJob+':user'));
    await sync();
    await check([first, nextJob+':user']);
    // While this receipt changes ID, a third submission is already pending.
    const lastJob = 'c'.repeat(32);
    await page.evaluate(({tid,text,lastJob,prior}) => rememberSent(tid,text,lastJob,true,prior),
      {tid,text,lastJob,prior:[first,nextJob+':user']});
    messages[messages.length-1] = user(second);
    await sync();
    await check([first, second, 'local:'+lastJob]);
    messages.push(user(lastJob+':user'));
    await sync();
    await check([first, second, lastJob+':user']);
    state.status = 'completed';
    await page.reload();
    await page.locator('[data-message-id="'+second+'"]').waitFor();
    await check([first, second, lastJob+':user']);
    assert.equal(state.posts, 1, 'only the initial Enter submits a request');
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
    await page.evaluate(() => { window.tickSync(); window.tickSync(); });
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

async function checkSplitFinal(browser) {
  const {page,messages,errors,state}=await openCodex(browser,390);
  try {
    const text='上一轮完成', repeated=tid+':line:24:final', only=tid+':line:32:final';
    const reply=id=>({id,role:'assistant',phase:'final_answer',text});
    const end=n=>({id:tid+':line:'+n+':end',role:'system',phase:'turn_completed',text:'本轮已完成'});
    const done=id=>page.evaluate(row=>handleStreamEvent(row),{...reply(id),thread_id:tid,op:'done',final_id:id});
    messages.push({id:'from-phone',role:'user',text:'手机发送'},reply(tid+':line:22'),end(24));
    await done(repeated);
    await page.locator('[data-message-id="'+tid+':line:22"]').waitFor();
    assert.equal(await page.locator('.bubble.assistant').count(),2,'a late completion must not repeat a reply');
    // Simulate an existing cache entry left by a previous client.
    await page.evaluate(({tid,row})=>{
      const entry=cachedThreadEntry(tid);
      entry.messages.push(row);cacheThread(tid,entry);
      bubble(row.role,row.text,$('messages'),row.id,row.phase);
    },{tid,row:reply(repeated)});
    messages.push({id:'back-at-desk',role:'user',text:'回到电脑'},reply(only),end(32));
    await done(only);
    await page.locator('[data-message-id="'+only+'"]').waitFor();
    assert.equal(await page.locator('[data-message-id="'+repeated+'"]').count(),0);
    assert.equal(await page.evaluate(id=>cachedThreadEntry(selectedThread.id).messages.some(m=>m.id===id),repeated),false);
    assert.equal(await page.locator('.bubble.assistant').count(),3,'keep real replies with identical text');
    await page.reload();await page.locator('[data-message-id="'+only+'"]').waitFor();
    assert.equal(await page.locator('.bubble.assistant').count(),3);
    assert.equal(state.posts,0);assert.deepEqual(errors,[]);
  } finally {await page.close()}
}

async function checkRepeatedHistoricalReceipt(browser) {
  const {page,state}=await openCodex(browser);
  try {
    const result=await page.evaluate(({tid})=>{
      rememberSent(tid,'same old text','b'.repeat(32));
      rememberSent(tid,'same old text','c'.repeat(32));
      const rows=[{id:'one-native-receipt',role:'user',text:'same old text'}];
      const ids=()=>new Set(threadCache.get(tid).messages.filter(x=>x.pending).map(x=>x.id));
      reconcilePending(tid,rows,ids());
      const afterFirst=ids().size;
      reconcilePending(tid,rows,ids());
      const afterSecond=ids().size;
      cacheThread(tid,threadCache.get(tid));
      return {afterFirst,afterSecond,remaining:threadCache.get(tid).messages.find(x=>x.pending)};
    },{tid});
    assert.equal(result.afterFirst,1);
    assert.equal(result.afterSecond,1,'one historical receipt confirms only one pending send across repeated scans');
    assert(result.remaining.priorUserIds.includes('one-native-receipt'),'receipt ownership stays with unresolved cached message');
    state.nextCursor='older-page';state.olderMessages=[{id:'one-native-receipt',role:'user',text:'same old text'}];
    await page.reload();await page.locator('[data-message-id="answer"]').waitFor();
    await page.waitForFunction(()=>[...olderPendingReads.values()].some(lane=>!lane.busy));
    assert.equal(await page.evaluate(tid=>threadCache.get(tid).messages.filter(x=>x.pending).length,tid),1,'receipt ownership survives a reload and historical scan');
    assert.equal(state.posts,0);

  } finally {await page.close()}
}

async function checkOldPending(browser, width) {
  const {page,state,text,errors}=await openCodex(browser,width);
  try {
    state.nextCursor='older-page';state.olderMessages=[{id:'old-native',role:'user',text:'old confirmed message'}];
    await page.evaluate(({tid})=>{
      rememberSent(tid,'old confirmed message','b'.repeat(32));
      const saved=threadCache.get(tid);cacheThread(tid,saved);
    },{tid});
    await page.reload();
    await page.locator('[data-message-id="answer"]').waitFor();
    await page.waitForFunction(()=>!document.querySelector('[data-message-id="local:'+ 'b'.repeat(32)+'"]'));
    assert(state.oldReads>=1,'older native page was read for confirmation');
    assert.equal(await page.locator('[data-message-id="old-native"]').count(),0,'old confirmed message is not appended after recent answers');
    assert.equal(state.posts,0,'confirmation never resends');
    assert.equal(await page.locator('.bubble.user').count(),1);
    fs.mkdirSync('artifacts/message-reconciliation',{recursive:true});
    await page.screenshot({path:'artifacts/message-reconciliation/old-pending-'+width+'.png',animations:'disabled'});
    assert.deepEqual(errors,[]);
  } finally {await page.close()}
}

async function checkOldPendingRecovery(browser) {
  const {page,state,errors}=await openCodex(browser);
  try {
    state.nextCursor='older-page';state.olderError=true;
    state.olderMessages=[{id:'old-native',role:'user',text:'old confirmed message'}];
    await page.evaluate(({tid})=>rememberSent(tid,'old confirmed message','b'.repeat(32)),{tid});
    await page.reload();await page.locator('[data-message-id="answer"]').waitFor();
    await page.waitForFunction(()=>[...olderPendingReads.values()].some(lane=>!lane.busy&&lane.retryAfter>Date.now()));
    assert.equal(await page.locator('[data-message-id="local:'+ 'b'.repeat(32)+'"]').count(),1,'failed reconciliation keeps the original send');
    state.olderError=false;await page.reload();
    await page.waitForFunction(()=>!document.querySelector('[data-message-id="local:'+ 'b'.repeat(32)+'"]'));
    assert.equal(state.posts,0);assert.deepEqual(errors,[]);
  }finally{await page.close()}
}

async function checkKnownRepeatedAndActive(browser) {
  const {page,state,text,errors}=await openCodex(browser);
  try {
    state.nextCursor='older-page';state.status='waiting';
    state.olderMessages=[{id:'older-repeated',role:'user',text:'same words'},{id:'active-native',role:'user',text}];
    await page.evaluate(({tid,job,text})=>{
      rememberSent(tid,'same words','c'.repeat(32),true,['older-repeated']);
      rememberSent(tid,text,job);
      trackedJobs[job]={threadId:tid,machine:currentMachine,status:'waiting',text};saveTrackedJobs();
    },{tid,job,text});
    await page.reload();await page.locator('[data-message-id="answer"]').waitFor();
    await page.waitForFunction(()=>[...olderPendingReads.values()].some(lane=>!lane.busy));
    assert.equal(await page.locator('[data-message-id="local:'+ 'c'.repeat(32)+'"]').count(),1,'a known earlier use of the same words cannot acknowledge this send');
    assert.equal(await page.locator('#queuedInstructions .queued-instruction').count(),1,'real waiting job remains queued');
    assert.equal(await page.evaluate(job=>trackedJobs[job]?.status,job),'waiting');
    assert.equal(state.posts,0);assert.deepEqual(errors,[]);
  }finally{await page.close()}
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH || undefined});
  try {
    const results = await Promise.allSettled([checkDispatch(browser), checkExternal(browser), checkHistoryBeforeDispatch(browser),checkOldPending(browser,1280),checkOldPending(browser,390),checkOldPendingRecovery(browser),checkKnownRepeatedAndActive(browser),checkRepeatedHistoricalReceipt(browser),checkSplitFinal(browser),checkFirstTurnReceipt(browser)]);
    for (const [index, result] of results.entries()) {
      if (result.status === 'rejected') console.error(['dispatch','external','early history','old desktop','old mobile','old recovery','repeated/active','receipt ownership','split completion','first turn receipt'][index], result.reason);
    }
    assert(results.every(r => r.status === 'fulfilled'));
    console.log('PASS Codex dispatch/history/SSE, first-turn ID change, repeated text, old-page cleanup on desktop/mobile, offline recovery, known prior rows and active queue preservation');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
