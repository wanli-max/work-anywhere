// Real isolated API/SQLite and synthetic success history; callbacks are mocked, never models.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_forward_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const pending=[];readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  async function device(width){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   await page.locator('[data-message-id="source-answer"]').waitFor();
   return {context,page,errors};
  }
  async function open(page){
   await page.locator('[data-message-id="source-answer"] .forward-message').click();
   await page.click('#forwardSelectionNext');await page.locator('#forwardDialog[open]').waitFor();
  }
  async function close(page){await page.click('#forwardCancel');await page.click('#forwardSelectionCancel')}
  for(const width of [1280,390]){
   await command({op:'reset'});const {context,page,errors}=await device(width);
   await page.fill('#reply','普通消息草稿不要改变');
   await open(page);await page.waitForFunction(()=>!document.querySelector('#forwardSend').disabled);
   assert.equal(await page.locator('#forwardTo').inputValue(),'bob','frequency 3 beats more recent recipient with count 2');
   await page.screenshot({path:'artifacts/forward-history-'+width+'.png'});
   await close(page);assert.equal((await command({op:'peek'})).hooks,0);
   const usersPattern='**/api/inbox/users';let release,entered;
   const gate=new Promise(r=>release=r),seen=new Promise(r=>entered=r);
   await page.route(usersPattern,async route=>{const response=await route.fetch();entered();await gate;await route.fulfill({response})});
   await open(page);await seen;await page.selectOption('#forwardTo','carol');release();
   await page.waitForFunction(()=>!document.querySelector('#forwardSend').disabled);
   assert.equal(await page.locator('#forwardTo').inputValue(),'carol','late frequency response cannot overwrite manual choice');
   await page.unroute(usersPattern);await page.fill('#forwardNote','合成附言');
   let releasePost,accepted;const postGate=new Promise(r=>releasePost=r),postSeen=new Promise(r=>accepted=r);
   const sendPattern='**/api/inbox/send';let posts=0;
   await page.route(sendPattern,async route=>{posts++;const response=await route.fetch();accepted();await postGate;await route.fulfill({response})});
   await page.click('#forwardSend');await postSeen;assert(await page.locator('#forwardClose').isDisabled());
   await page.keyboard.press('Escape');assert(await page.locator('#forwardDialog').evaluate(d=>d.open));
   await page.locator('#forwardSend').evaluate(button=>button.click());assert.equal(posts,1);releasePost();
   await page.waitForFunction(()=>!document.querySelector('#forwardDialog').open);await page.unroute(sendPattern);
   let state=await command({op:'peek'});assert.equal(state.hooks,1);assert.equal(state.history.find(r=>r.recipient==='carol').successes,3);
   const other=await device(width===390?1280:390);await open(other.page);
   await other.page.waitForFunction(()=>!document.querySelector('#forwardSend').disabled);
   assert.equal(await other.page.locator('#forwardTo').inputValue(),'carol','a fresh second device uses server history, not local last-used state');
   await other.context.close();
   await open(page);await page.waitForFunction(()=>!document.querySelector('#forwardSend').disabled);
   posts=0;await page.route(sendPattern,async route=>{posts++;const response=await route.fetch();assert.equal(response.status(),200);await route.abort('failed')});
   await page.click('#forwardSend');await page.waitForFunction(()=>!document.querySelector('#forwardDialog').open);await page.unroute(sendPattern);
   state=await command({op:'peek'});assert.equal(posts,1);assert.equal(state.hooks,2);assert.equal(state.history.find(r=>r.recipient==='carol').successes,4);
   await command({op:'remove_carol'});await open(page);await page.waitForFunction(()=>!document.querySelector('#forwardSend').disabled);
   assert.equal(await page.locator('#forwardTo').inputValue(),'bob');assert.equal(await page.locator('#forwardTo option[value="carol"]').count(),0);await close(page);
   await page.route(usersPattern,async route=>{const response=await route.fetch(),data=await response.json();data.preferred_recipient=null;data.recipient_history=[];data.history_warning='合成统计暂不可用，请手动选择';await route.fulfill({json:data})});
   await open(page);await page.waitForFunction(()=>document.querySelector('#forwardHistoryNote').textContent.includes('统计暂不可用'));
   assert.equal(await page.locator('#forwardTo').inputValue(),'');await page.selectOption('#forwardTo','bob');
   assert.equal((await command({op:'peek'})).hooks,2);await close(page);await page.unroute(usersPattern);
   await page.route(usersPattern,async route=>{const response=await route.fetch(),data=await response.json();delete data.forward_capabilities;await route.fulfill({json:data})});
   await open(page);await page.locator('#forwardError').filter({hasText:'更新服务'}).waitFor();assert(await page.locator('#forwardSend').isDisabled());
   await close(page);assert.equal(await page.locator('#reply').inputValue(),'普通消息草稿不要改变');assert.deepEqual(errors,[]);
   await context.close();
  }
  console.log('PASS real HTTP recipient frequency/tie/persistence, second device, manual late selection, no cancel counts, one POST/hook after lost response, candidate removal, history failure/old-server guards at 1280/390');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>child.once('exit',resolve))}
})().catch(error=>{console.error(error);process.exitCode=1});
