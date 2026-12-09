// Actual HTTP/relay/bridge -> a dedicated Python child. Catalog/transcript are synthetic; no models.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs'),crypto=require('crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const observedWithin=promise=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('controlled interrupt request was not observed')),7000);promise.then(value=>{clearTimeout(timer);resolve(value)},error=>{clearTimeout(timer);reject(error)})});
(async()=>{
 for(const layout of (process.env.CURRENT_BACKEND==='gemini-standalone'?['gemini-standalone']:['cli','desktop'])){
  const child=spawn(process.env.PYTHON||'python',['-u',layout==='gemini-standalone'?'scripts/test_gemini_standalone_interrupt.py':'scripts/test_current_turn_interrupt.py','--browser-fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,CURRENT_LAYOUT:layout}});
  let stderr='';child.stderr.on('data',chunk=>stderr+=chunk);const values=[],waiters=[];
  readline.createInterface({input:child.stdout}).on('line',line=>{try{const value=JSON.parse(line);if(waiters.length)waiters.shift()(value);else values.push(value)}catch{}});
  const next=()=>values.length?Promise.resolve(values.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture timeout: '+stderr.slice(-2000))),12000);waiters.push(value=>{clearTimeout(timer);resolve(value)})});
  const command=async op=>{child.stdin.write(JSON.stringify({op})+'\n');return next()};let browser;
  try{
   const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
   browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
   for(const width of [1280,390]){
    if(width===390)await command('start');
    const context=await browser.newContext({viewport:{width,height:900}});
    await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true,sameSite:'Lax'}]);
    const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(provider=>{localStorage.setItem('workanywhere-provider',provider);localStorage.setItem('workanywhere-send-mode','direct')},layout==='gemini-standalone'?'gemini':'claude');
    await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
    await page.waitForFunction(()=>document.querySelector('#send').dataset.mode==='stop');
    const imageId=crypto.randomBytes(16).toString('hex');
    const queuedResponse=await context.request.post(base+'/api/codex/threads/'+fixture.thread+'/turns?machine=host',{data:{text:'保留的排队消息',mode:'queue',confirmed:true,images:[{id:imageId,name:'queue.png',data:'data:image/png;base64,'+fixture.png}]}});
    assert.equal(queuedResponse.status(),202);const queued=await queuedResponse.json();
    await page.locator('#reply').fill('停止时保留的输入草稿');
    await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'draft.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
    await page.waitForFunction(()=>composerImages().length===1&&composerImages()[0].data);const draft=await page.evaluate(()=>composerImages()[0].id);
    await page.locator('#stop').waitFor({state:'visible'});assert.notEqual(await page.locator('#send').getAttribute('data-mode'),'stop');
    const bounds=await page.locator('#stop').boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1&&bounds.y>=0&&bounds.y+bounds.height<=901);
    if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/current-turn-'+layout+'-'+width+'.png',animations:'disabled'})}
    const url='**/api/codex/threads/'+fixture.thread+'/interrupt*';
    let release,seen,posts=0;const gate=new Promise(resolve=>release=resolve),observed=new Promise(resolve=>seen=resolve);
    await page.route(url,async route=>{posts++;const response=await route.fetch();seen();await gate;await route.fulfill({response})});
    await page.locator('#stop').focus();await page.keyboard.press('Enter');await observedWithin(observed);
    assert(await page.locator('#stop').isDisabled());await page.keyboard.press('Enter');assert.equal(posts,1);
    assert.equal((await command('peek')).running,false,'the actual child process must have exited');
    release();await page.waitForFunction(()=>!stopBusy);await page.unroute(url);
    await page.waitForFunction(()=>selectedThread?.runtime_phase==='waiting');
    assert.equal(await page.locator('#reply').inputValue(),'停止时保留的输入草稿');assert.equal(await page.evaluate(()=>composerImages()[0].id),draft);
    assert((await page.locator('#messages').innerText()).includes('已有输出'));
    assert((await command('peek')).waiting.includes(queued.job_id));
    const asset=await context.request.get(base+'/api/codex/threads/'+fixture.thread+'/attachments/'+imageId+'?machine=host');assert.deepEqual(await asset.body(),Buffer.from(fixture.png,'base64'));
    assert(await page.locator('#stop').isHidden(),'waiting-only is not a running turn');
    // Fail before mutation, then retry. No queue cleanup or draft rewrite is permitted.
    await command('start');await page.waitForFunction(()=>selectedThread?.interrupt_control&&document.querySelector('#stop').offsetWidth>0);
    await page.route(url,route=>route.fulfill({status:503,json:{error:'synthetic interrupt outage'}}));
    await page.click('#stop');await page.waitForFunction(()=>!stopBusy&&document.querySelector('#composeError').textContent.includes('停止未确认'));
    assert((await command('peek')).running);await page.unroute(url);
    // Lose a response after the real process has been interrupted; recover by reading the recorded request.
    let lost=0;await page.route(url,async route=>{lost++;await route.fetch();await route.abort('connectionreset')});
    await page.click('#stop');await page.waitForFunction(()=>!stopBusy&&document.querySelector('#composeError').textContent.includes('该轮次已结束'));
    await page.unroute(url);assert.equal(lost,1);assert(!(await command('peek')).running);
    // Dispatch a captured old target after natural completion and after a new process starts.
    await command('start');await page.waitForFunction(()=>selectedThread?.interrupt_control&&document.querySelector('#stop').offsetWidth>0);
    let unblock,seenOld;const hold=new Promise(resolve=>unblock=resolve),oldSeen=new Promise(resolve=>seenOld=resolve);
    await page.route(url,async route=>{seenOld();await hold;await route.continue()});
    await page.click('#stop');await observedWithin(oldSeen);await command('finish');const fresh=await command('start');unblock();
    await page.waitForFunction(()=>!stopBusy);await page.unroute(url);
    const state=await command('peek');assert(state.running);assert.equal(state.job_id,fresh.job_id,'stale request must not stop the new process');
    assert.equal(await page.locator('#reply').inputValue(),'停止时保留的输入草稿');assert.equal(await page.evaluate(()=>composerImages()[0].id),draft);
    await page.waitForFunction(jid=>selectedThread?.interrupt_control?.job_id===jid,fresh.job_id);
    await page.evaluate(()=>{window.stopOriginalControl=selectedThread.interrupt_control;selectedThread.can_stop_current=false;selectedThread.interrupt_control=null;selectedThread.stop_reason='原生窗口未提供可确认的中断能力';refreshComposerMode()});
    let unsupportedPosts=0;const countUnsupported=req=>{if(req.url().includes('/interrupt'))unsupportedPosts++};page.on('request',countUnsupported);
    await page.click('#stop');assert((await page.locator('#composeError').innerText()).includes('未提供'));assert.equal(unsupportedPosts,0);page.off('request',countUnsupported);
    await page.evaluate(()=>{selectedThread.can_stop_current=true;selectedThread.interrupt_control=window.stopOriginalControl;refreshComposerMode()});
    // Deliver an old response after a controlled machine/thread navigation. Its status must not overwrite the new context.
    let releaseLate,seeLate;const lateGate=new Promise(resolve=>releaseLate=resolve),lateObserved=new Promise(resolve=>seeLate=resolve);
    await page.route(url,async route=>{const response=await route.fetch();seeLate();await lateGate;await route.fulfill({response})});
    await page.click('#stop');await observedWithin(lateObserved);
    await page.evaluate(()=>{window.stopOriginalThread=selectedThread;window.stopOriginalMachine=currentMachine;window.stopOriginalEpoch=machineEpoch;machineEpoch++;currentMachine='controlled-other-machine';selectedThread={id:'controlled-other-thread',title:'另一会话',runtime_phase:'idle',status:{type:'idle'}};$('reply').value='另一会话草稿';composeError('另一会话状态')});
    releaseLate();await page.waitForFunction(()=>!stopBusy);
    assert.equal(await page.locator('#reply').inputValue(),'另一会话草稿');assert.equal(await page.locator('#composeError').innerText(),'另一会话状态');
    await page.unroute(url);await page.evaluate(()=>{selectedThread=window.stopOriginalThread;currentMachine=window.stopOriginalMachine;machineEpoch=window.stopOriginalEpoch});
    await command('finish');
    await page.locator('#reply').fill('停止后继续发送');
    const sentAgain=page.waitForResponse(response=>response.request().method()==='POST'&&response.url().includes('/turns'));
    await page.click('#send');if(await page.locator('#confirmDialog').evaluate(dialog=>dialog.open))await page.click('#confirmSend');
    const response=await sentAgain;assert.equal(response.status(),202);const resumed=await response.json();
    assert.equal(response.request().postDataJSON().text,'停止后继续发送');assert.equal(response.request().postDataJSON().images[0].id,draft);
    const kept=await command('peek');assert(kept.waiting.includes(queued.job_id)&&kept.waiting.includes(resumed.job_id));
    assert.deepEqual(errors,[]);await context.close();
   }
   console.log('PASS '+layout+' 1280/390: actual child exit, queue/assets/draft/output preserved, keyboard, failure, lost response, stale/new-turn/context races and unsupported control');
  }catch(error){console.error(stderr.slice(-3500));throw error}
  finally{if(browser)await browser.close();child.stdin.end('{"op":"stop"}\n');await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})})}
 }
})().catch(error=>{console.error(error);process.exitCode=1});
