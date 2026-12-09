// Old text inbox -> actual isolated API/target bridge. No models or real recipients.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn('python',['-u','scripts/legacy_inbox_fixture.py'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',s=>stderr+=s);const values=[],waiting=[];
 readline.createInterface({input:child.stdout}).on('line',s=>{try{const value=JSON.parse(s);if(waiting.length)waiting.shift()(value);else values.push(value)}catch{}});
 const next=()=>values.length?Promise.resolve(values.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr.slice(-2000))),15000);waiting.push(v=>{clearTimeout(timer);resolve(v)})});
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390])for(const quick of [false,true]){
   child.stdin.write(JSON.stringify({op:'reset'})+'\n');const {mid}=await next();
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(error.message));page.setDefaultTimeout(9000);
   if(process.env.LEGACY_BASELINE_HTML)await page.route(base+'/',route=>route.fulfill({contentType:'text/html',body:fs.readFileSync(process.env.LEGACY_BASELINE_HTML)}));
   await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','claude'));
   await page.goto(base);await page.locator('.thread').first().waitFor();if(width===1280){await page.locator('.thread').first().click();await page.locator('#reply').fill('unrelated composer draft')}
   await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
   await page.waitForFunction(()=>!document.getElementById('inboxTargetMachine').disabled);
   await page.selectOption('#inboxTargetMachine',process.env.LEGACY_BASELINE_CURRENT?'receiver':'mirror');
   const target=quick?JSON.stringify({kind:'quick',provider:'claude'}):JSON.stringify({kind:'thread',thread_id:fixture.thread});
   await page.waitForFunction(value=>[...document.querySelector('#inboxTargetThread').options].some(o=>o.value===value),target);
   await page.selectOption('#inboxTargetThread',target);await page.fill('#inboxTargetModel','synthetic-extra');
   await page.evaluate(()=>{const original=Storage.prototype.setItem;Storage.prototype.setItem=function(k,v){if(k.startsWith('working996-job'))throw Error('synthetic display storage fault');return original.call(this,k,v)}});
   if(process.env.LEGACY_BASELINE_HTML&&!process.env.LEGACY_BASELINE_CURRENT){
    let sent=0;page.on('request',r=>{if(r.method()==='POST'&&r.url().includes('/turns'))sent++});
    await page.click('#inboxDispatch');await page.waitForFunction(()=>document.getElementById('inboxError').textContent.includes('找不到所选会话'));
    assert.equal(sent,0);console.log('REPRODUCED old picker shows remote target but current-list lookup rejects it before POST');await context.close();return;
   }
   const response=page.waitForResponse(r=>r.request().method()==='POST'&&(/\/turns(?:\?|$)/.test(r.url())||r.url().includes('/quick-chat')));
   await page.click('#inboxDispatch');const received=await response;assert.equal(received.status(),202,await received.text());const accepted=await received.json();
   await page.waitForFunction(()=>!document.getElementById('inboxDispatch').disabled);
   if(process.env.LEGACY_BASELINE_CURRENT){assert((await page.locator('#inboxError').innerText()).includes('失败'));console.log('REPRODUCED old text handoff returns 202 but display storage fault is reported as send failure');await context.close();return;}
   assert(!(await page.locator('#inboxError').innerText()).includes('失败'),'accepted handoff must not be reported as failed');
   const tracked=await page.evaluate(id=>trackedJobs[id],accepted.job_id);assert(tracked);assert.equal(tracked.machine,'mirror');assert.equal(tracked.threadId,accepted.thread_id);
   const job=await context.request.get(base+'/api/codex/jobs/'+accepted.job_id+'?machine=mirror');assert.equal(job.status(),200);assert.equal((await job.json()).model,'synthetic-extra');
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/legacy-inbox-ack-'+width+'-'+quick+'.png',fullPage:true})}

   assert.deepEqual(errors,[]);await context.close();
  }
  for(const width of [1280,390]){
   child.stdin.write(JSON.stringify({op:'reset'})+'\n');await next();
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(error.message));page.setDefaultTimeout(9000);await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','claude'));
   await page.goto(base);await page.locator('.thread').first().waitFor();
   await page.click('#inboxButton');await page.locator('.inbox-item').first().click();await page.waitForFunction(()=>!document.getElementById('inboxTargetMachine').disabled);
   await page.selectOption('#inboxTargetMachine','mirror');const target=JSON.stringify({kind:'thread',thread_id:fixture.thread});
   await page.waitForFunction(value=>[...document.querySelector('#inboxTargetThread').options].some(o=>o.value===value),target);await page.selectOption('#inboxTargetThread',target);
   let release,notify,posts=0;const gate=new Promise(r=>release=r),ready=new Promise(r=>notify=r);
   await page.route(/\/turns(?:\?|$)/,async route=>{posts++;const response=await route.fetch();assert.equal(response.status(),202);notify(await response.json());await gate;await route.fulfill({response})});
   await page.click('#inboxDispatch');const accepted=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('held handoff not observed')),10000);ready.then(v=>{clearTimeout(timer);resolve(v)})});
   await page.evaluate(()=>renderInboxDelivery());assert(await page.locator('#inboxDispatch').isDisabled(),'background refresh must not enable duplicate send');
   await page.click('#inboxClose');await page.locator('.thread').first().click();await page.locator('#reply').fill('new draft after leaving inbox');
   const source=await page.evaluate(()=>({machine:currentMachine,thread:selectedThread.id}));release();await page.waitForFunction(()=>!legacyInboxBusy);
   assert.deepEqual(await page.evaluate(()=>({machine:currentMachine,thread:selectedThread.id})),source);assert.equal(await page.locator('#reply').inputValue(),'new draft after leaving inbox');assert.equal(posts,1);
   assert.equal(await page.evaluate(id=>trackedJobs[id].machine,accepted.job_id),'mirror');assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS old text handoff 202/storage recovery/target-machine binding at 1280/390 existing and quick-chat; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
