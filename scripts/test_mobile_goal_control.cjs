// Actual temporary API/relay/bridge/journal; native Goal and start calls are synthetic.
const {spawn}=require('child_process'),readline=require('readline'),fs=require('fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_goal_control.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const lines=readline.createInterface({input:child.stdout}),pending=[];
 lines.on('line',line=>pending.shift()?.resolve(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);pending.push({resolve:data=>{clearTimeout(timer);resolve(data)}})});
 const refreshGoal=async page=>{if(!await page.locator('#goalDetails').isVisible())await page.locator('#goalObjectiveText').click();await page.locator('#goalRefreshBtn').click()};
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [1280,390]){
   await command({op:'state',status:'paused',objective:'隔离目标 '+width,running:false});
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   await page.locator('#goalCard').waitFor();
   // A provider correction may retain the same thread id and machine. Old Goal
   // reads must not apply to the corrected non-Codex identity.
   assert.equal(await page.evaluate(()=>isCodexThread({id:selectedThread.id})),false,'unknown provider has no native Goal capability');
   for(const provider of ['claude','gemini'])for(const status of [200,404]){
    let release,entered;const held=new Promise(r=>release=r),seen=new Promise(r=>entered=r);
    const pattern='**/api/codex/threads/*/goal*';
    await page.route(pattern,async route=>{entered();await held;await route.fulfill({status,json:status===200?{goal:{objective:'STALE CODEX GOAL',status:'active'}}:{detail:'Not found'}})});
    await page.evaluate(()=>{window.providerRead=refreshThreadGoal(selectedThread.id)});await seen;
    await page.evaluate(provider=>{selectedThread={...selectedThread,provider,goal:null};renderGoalCard(null);composeError('当前后端自己的错误')},provider);
    release();await page.evaluate(()=>window.providerRead);
    assert.equal(await page.locator('#goalCard').isVisible(),false);
    assert.equal(await page.locator('#composeError').innerText(),'当前后端自己的错误');
    assert.equal(await page.evaluate(()=>selectedThread.goal),null);
    await page.unroute(pattern);
    let requests=0;await page.route(pattern,route=>{requests++;return route.abort()});
    await page.evaluate(async()=>{await refreshThreadGoal(selectedThread.id);selectedThread.provider=undefined;await refreshThreadGoal(selectedThread.id)});
    assert.equal(requests,0,'non-Codex and unknown identities never read Goal');await page.unroute(pattern);
    await page.evaluate(()=>{selectedThread.provider='codex'});
    await page.evaluate(()=>refreshThreadGoal(selectedThread.id));
   }
   await page.locator('#reply').fill('保留我的普通消息草稿');
   await command({op:'state',running:true});await refreshGoal(page);
   await page.waitForFunction(()=>document.querySelector('#goalRuntimeText').textContent.includes('运行中'));
   const before=await command({op:'peek'});
   await page.click('#goalToggleBtn');await page.waitForFunction(()=>!document.querySelector('#goalToggleBtn').disabled);
   assert.match(await page.locator('#composeError').innerText(),/执行|占用/);
   assert.equal((await command({op:'peek'})).starts,before.starts);
   assert.equal(await page.locator('#reply').inputValue(),'保留我的普通消息草稿');
   await command({op:'state',running:false});await refreshGoal(page);
   await page.waitForFunction(()=>document.querySelector('#goalRuntimeText').textContent.includes('空闲'));
   await page.click('#goalEditBtn');await page.locator('#goalDialog[open]').waitFor();
   await page.locator('#goalObjective').fill('我的编辑草稿 '+width);
   await command({op:'state',objective:'其他窗口已经修改'});
   await page.click('#goalSave');await page.locator('#goalError').filter({hasText:'其他页面'}).waitFor();
   assert.equal(await page.locator('#goalObjective').inputValue(),'我的编辑草稿 '+width);
   await page.click('#goalReviewLatest');await page.locator('#goalLatest').filter({hasText:'其他窗口已经修改'}).waitFor();
   assert.equal(await page.locator('#goalObjective').inputValue(),'我的编辑草稿 '+width);
   await page.screenshot({path:'artifacts/goal-conflict-'+width+'.png'});
   await page.click('#goalAcceptLatest');await page.click('#goalSave');await page.waitForFunction(()=>!document.querySelector('#goalDialog').open);
   assert.equal((await command({op:'peek'})).goal.objective,'我的编辑草稿 '+width);
   await page.click('#goalEditBtn');await page.locator('#goalDialog[open]').waitFor();
   await page.click('#goalCancel');assert.equal(await page.locator('#reply').inputValue(),'保留我的普通消息草稿');
   await page.click('#goalEditBtn');await page.locator('#goalDialog[open]').waitFor();
   await page.locator('#goalObjective').fill('成功保存 '+width);await page.locator('#goalStartNow').check();
   let releaseLost,acceptedLost;const lostGate=new Promise(r=>releaseLost=r),lostAccepted=new Promise(r=>acceptedLost=r);
   let posts=0;const pattern='**/api/codex/threads/*/goal*';
   await page.route(pattern,async route=>{
    if(route.request().method()!=='POST')return route.continue();
    posts++;const response=await route.fetch();assert.equal(response.status(),200);acceptedLost();await lostGate;await route.abort('failed');
   });
   const starts=(await command({op:'peek'})).starts;
   await page.click('#goalSave');await lostAccepted;await page.keyboard.press('Escape');assert(await page.locator('#goalDialog').evaluate(d=>d.open));
   await page.evaluate(()=>{document.querySelector('#goalForm').requestSubmit();document.querySelector('#goalForm').requestSubmit()});releaseLost();
   await page.waitForFunction(()=>!document.querySelector('#goalDialog').open);
   assert.equal(posts,1);assert.equal((await command({op:'peek'})).starts,starts+1);
   assert.equal(await page.locator('#goalObjectiveText').innerText(),'成功保存 '+width);
   await page.unroute(pattern);await page.reload();await page.locator('#goalCard').waitFor();
   assert.equal(await page.locator('#goalObjectiveText').innerText(),'成功保存 '+width);
   // Cancel a delayed preflight: no POST may appear after the user closes the form.
   await page.click('#goalEditBtn');await page.locator('#goalDialog[open]').waitFor();
   let release,seen;const gate=new Promise(r=>release=r),entered=new Promise(r=>seen=r);
   await page.route(pattern,async route=>{if(route.request().method()==='POST'){posts++;return route.continue()}seen();await gate;await route.continue()});
   await page.click('#goalSave');await entered;await page.click('#goalCancel');release();
   await page.waitForFunction(()=>goalPending.size===0);assert.equal(posts,1);await page.unroute(pattern);
   let legacyPosts=0;
   await page.route(pattern,async route=>{if(route.request().method()==='POST'){legacyPosts++;return route.abort()}return route.fulfill({json:{goal:{objective:'旧桥接',status:'active'}}})});
   await page.click('#goalToggleBtn');await page.locator('#composeError').filter({hasText:'升级桥接'}).waitFor();assert.equal(legacyPosts,0);await page.unroute(pattern);
   await command({op:'state',cache_warning:true});await refreshGoal(page);
   await page.waitForFunction(()=>document.querySelector('#goalRuntimeText').textContent.includes('缓存目标'));
   if(!await page.locator('#goalDetails').isVisible())await page.locator('#goalObjectiveText').click();
   await page.locator('#goalRuntimeText').filter({hasText:'缓存目标'}).waitFor();
   await page.click('#goalToggleBtn');await page.locator('#composeError').filter({hasText:'缓存目标'}).waitFor();
   const runtimeBox=await page.locator('#goalRuntimeText').boundingBox();assert(runtimeBox.x>=0&&runtimeBox.x+runtimeBox.width<=width+1);
   await page.screenshot({path:'artifacts/goal-runtime-warning-'+width+'.png'});
   await command({op:'state',cache_warning:false});
   // An old refresh begun during the POST must not roll the committed card back.
   await command({op:'state',status:'paused'});await refreshGoal(page);
   await page.waitForFunction(()=>document.querySelector('#goalToggleBtn').dataset.nextStatus==='active');
   let unlockPost,unlockRead,postSeen,readSeen;
   const postGate=new Promise(r=>unlockPost=r),readGate=new Promise(r=>unlockRead=r),postEntered=new Promise(r=>postSeen=r),readEntered=new Promise(r=>readSeen=r);
   let writing=false,heldRead=false;
   await page.route(pattern,async route=>{
    if(route.request().method()==='POST'){writing=true;postSeen();await postGate;return route.fulfill({response:await route.fetch()})}
    if(writing&&!heldRead){heldRead=true;const response=await route.fetch();readSeen();await readGate;return route.fulfill({response})}
    return route.continue();
   });
   await page.click('#goalToggleBtn');await postEntered;await refreshGoal(page);await readEntered;
   unlockPost();await page.waitForFunction(()=>goalPending.size===0&&document.querySelector('#goalStatusPill').dataset.status==='active');
   const oldRead=page.waitForResponse(response=>response.request().method()==='GET'&&response.url().includes('/goal'));
   unlockRead();await (await oldRead).finished();await page.evaluate(()=>new Promise(requestAnimationFrame));
   assert.equal(await page.locator('#goalStatusPill').getAttribute('data-status'),'active');await page.unroute(pattern);
   // A late accepted operation belongs to the old context, including its feedback.
   await command({op:'state',status:'paused'});await refreshGoal(page);
   await page.waitForFunction(()=>document.querySelector('#goalToggleBtn').dataset.nextStatus==='active');
   let releasePost,accepted;const hold=new Promise(r=>releasePost=r),saved=new Promise(r=>accepted=r);
   await page.route(pattern,async route=>{if(route.request().method()!=='POST')return route.continue();const response=await route.fetch();accepted();await hold;await route.fulfill({response})});
   await page.click('#goalToggleBtn');await saved;
   await page.evaluate(width=>{if(width===390){currentMachine='other-device';machineEpoch++}selectedThread={...selectedThread,...(width===1280?{id:'22222222-2222-4222-a222-222222222222'}:{}),goal:{objective:'新的会话',status:'paused'}};renderGoalCard(selectedThread.goal);composeError('新的会话提示')},width);
   releasePost();await page.waitForFunction(()=>goalPending.size===0);
   assert.equal(await page.locator('#goalObjectiveText').innerText(),'新的会话');
   assert.equal(await page.locator('#composeError').innerText(),'新的会话提示');
   await page.screenshot({path:'artifacts/goal-context-'+width+'.png'});
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS Goal control actual HTTP, occupied writer, preserved draft/conflict, lost-response readback, preflight cancel, late context, persistence at 1280/390; native RPC synthetic');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>child.once('exit',resolve))}
})().catch(error=>{console.error(error);process.exitCode=1});
