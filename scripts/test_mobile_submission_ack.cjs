const {openFixtureThread}=require('./browser_fixture.cjs');
// Actual API/relay/bridge queues. Browser faults only; no workers or model calls.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const desktop=process.env.ASSET_BACKEND==='desktop',provider=desktop||process.env.ASSET_BACKEND==='codex'?'codex':'claude';
 const child=spawn('python',['-u',desktop?'scripts/test_desktop_structured_attachments.py':'scripts/test_attachment_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',c=>stderr+=c);const values=[],waiters=[];
 readline.createInterface({input:child.stdout}).on('line',line=>{try{const value=JSON.parse(line);if(waiters.length)waiters.shift()(value);else values.push(value)}catch{}});
 const next=()=>values.length?Promise.resolve(values.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr.slice(-2000))),15000);waiters.push(v=>{clearTimeout(timer);resolve(v)})});
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390])for(const confirm of [false,true]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage();page.setDefaultTimeout(8000);let posts=0;
   page.on('request',r=>{if(r.method()==='POST'&&r.url().includes('/turns'))posts++});
   await page.addInitScript(({confirm,provider})=>{localStorage.setItem('workanywhere-provider',provider);localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast')},{confirm,provider});
   await page.goto(base+(provider==='codex'?'?codex=1':''));await openFixtureThread(page,'hello');
   await page.evaluate(confirm=>{if(accountPreferences)accountPreferences={...accountPreferences,sendMode:confirm?'confirm':'fast'};localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast');refreshComposerMode()},confirm);assert.equal(await page.evaluate(()=>fastMode()),!confirm);
   await page.waitForFunction(()=>imagePasteSupported===true).catch(async error=>{console.error('capability failure',await page.evaluate(()=>({currentMachine,workspaceProvider,workspaceConfigured,lastWorkspaceData,selected:selectedThread&&{id:selectedThread.id,provider:selectedThread.provider}})),stderr);throw error});
   await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'ack.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
   await page.waitForFunction(()=>composerImages()[0]?.data);
   await page.waitForFunction(()=>accountPreferencesUser&&composerImages()[0]?.stored);const diskScope=await page.evaluate(()=>draftDiskScope(imageDraftKey()));
   await page.locator('#reply').fill('accepted storage fault '+width+' '+confirm);
   await page.evaluate(()=>{window.originalStorageSet=Storage.prototype.setItem;Storage.prototype.setItem=function(key,value){if(key.startsWith('working996-job')||key==='workanywhere-tracked-jobs')throw new DOMException('synthetic storage fault','QuotaExceededError');return window.originalStorageSet.call(this,key,value)}});
   await page.evaluate(confirm=>{accountPreferences={...accountPreferences,sendMode:confirm?'confirm':'fast'};refreshComposerMode()},confirm);
   const received=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/turns'));
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.locator('#confirmDialog[open] #confirmSend').click();
   const response=await received.catch(async error=>{console.error('ack timeout', {width,confirm,posts}, await page.locator('body').innerText());throw error});assert.equal(response.status(),202);const accepted=await response.json();
   await page.waitForFunction(()=>!directBusy&&!document.getElementById('confirmSend').disabled);
   const visible=await page.locator('body').innerText();
   assert(!visible.includes('发送失败'), '202 must not be reported as send failure');// Storage writes are best effort in paneSession; the tracked receipt below proves acceptance.
   assert.equal(await page.locator('#reply').inputValue(),'','accepted draft is consumed');
   assert.equal(await page.evaluate(()=>composerImages().length),0);
   await page.evaluate(()=>draftAssetStore.writes);assert.equal(await page.evaluate(scope=>draftAssetStore.list(scope).then(rows=>rows.length),diskScope),0,'known 202 consumes the persisted draft too');
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/submission-ack-'+(desktop?'desktop-':provider+'-')+width+'-'+confirm+'.png',fullPage:true})}
   const tracked=await page.evaluate(id=>trackedJobs[id],accepted.job_id);assert(tracked);assert.equal(tracked.threadId,fixture.thread);
   assert.equal(tracked.attachments[0].id,accepted.attachments[0].id);assert.equal(posts,1);
   await page.evaluate(()=>{Storage.prototype.setItem=window.originalStorageSet});
   const job=await context.request.get(base+'/api/codex/jobs/'+accepted.job_id+'?machine=host');assert.equal(job.status(),200);
   assert.equal((await job.json()).attachments[0].id,accepted.attachments[0].id);
   child.stdin.write(JSON.stringify({op:'settle'})+'\n');await next();
   await page.reload();await page.waitForFunction(id=>[...document.querySelectorAll('[data-attachment-id="'+id+'"] img')].some(img=>img.naturalWidth===320),accepted.attachments[0].id);
   assert.equal(posts,1,'reload must not resend accepted request');
   await page.unrouteAll({behavior:'wait'});await context.close();
  }
  // A successful POST returns after a device switch with the same thread UUID.
  for(const width of [1280,390])for(const confirm of [false,true]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage();page.setDefaultTimeout(9000);
   await page.addInitScript(({confirm,provider})=>{localStorage.setItem('workanywhere-provider',provider);localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast')},{confirm,provider});
   await page.goto(base+(provider==='codex'?'?codex=1':''));await openFixtureThread(page,'hello');
   await page.evaluate(confirm=>{if(accountPreferences)accountPreferences={...accountPreferences,sendMode:confirm?'confirm':'fast'};localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast');refreshComposerMode()},confirm);assert.equal(await page.evaluate(()=>fastMode()),!confirm);
   await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'source.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
   await page.waitForFunction(()=>composerImages()[0]?.data);
   await page.waitForFunction(()=>accountPreferencesUser&&composerImages()[0]?.stored&&!composerImages()[0]?.staging);
   // Keep the simulated second source in every catalog response: an unregistered
   // currentMachine is correctly replaced by catalog reconciliation otherwise.
   const sourceMachine=await page.evaluate(()=>currentMachine),catalog=await (await context.request.get(base+'/api/codex/projects?machine='+encodeURIComponent(sourceMachine))).json();
   catalog.machines=[...(catalog.machines||[]),{id:'host/other-device',label:'Synthetic other device'}];
   await page.route('**/api/codex/projects*',route=>{
    const other=new URL(route.request().url()).searchParams.get('machine')==='host/other-device';
    return route.fulfill({json:{...catalog,machine:other?'host/other-device':sourceMachine}});
   });
   const original=await page.evaluate(()=>({key:imageDraftKey(),scope:draftDiskScope(imageDraftKey()),id:composerImages()[0].id,image:{...composerImages()[0]}}));
   await page.locator('#reply').fill('source machine held response');
   let release,notify;const gate=new Promise(r=>release=r),ready=new Promise(r=>notify=r);let posts=0;
   await page.route(/\/turns(?:\?|$)/,async route=>{if(route.request().method()!=='POST')return route.continue();posts++;const response=await route.fetch();assert.equal(response.status(),202);const data=await response.json();notify(data);await gate;await route.fulfill({response,json:data})});
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
   const accepted=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('held POST not received')),10000);ready.then(value=>{clearTimeout(timer);resolve(value)})});
   const before=await page.evaluate(()=>({machine:currentMachine,epoch:machineEpoch,thread:selectedThread.id}));
   await page.evaluate(image=>{currentMachine='host/other-device';machineEpoch++;machines.push({id:currentMachine,label:'Synthetic other device'});selectedThread={...selectedThread,_machine:currentMachine};selectedProject={...selectedProject,_machine:currentMachine};document.getElementById('reply').value='new device unsent draft';imageDrafts.set(imageDraftKey(),[{...image,id:'e'.repeat(32)}]);renderImageAttachments()},original.image);
   await page.waitForFunction(key=>{const entry=imageDrafts.get(key)?.[0];return entry&&!entry.file&&!entry.staging},original.key);await page.evaluate(()=>trimStoredDraftMetadata());assert.equal(await page.evaluate(key=>imageDrafts.has(key),original.key),false,'inactive confirmed metadata may be evicted without losing its persisted original');
   release();await page.waitForFunction(()=>!directBusy&&!document.getElementById('confirmSend').disabled);
   await page.evaluate(()=>draftAssetStore.writes);assert.equal(await page.evaluate(scope=>draftAssetStore.list(scope).then(rows=>rows.length),original.scope),0,'accepted source draft is consumed even after memory metadata eviction');
   assert.equal(await page.locator('#reply').inputValue(),'new device unsent draft');
   const tracked=await page.evaluate(id=>trackedJobs[id],accepted.job_id);assert.equal(tracked.machine,before.machine);assert.equal(tracked.threadId,before.thread);assert.equal(posts,1);assert.equal(tracked.attachments[0].id,original.id);
   assert.equal(await page.evaluate(key=>(imageDrafts.get(key)||[]).length,original.key),0);assert.equal(await page.evaluate(()=>composerImages()[0].id),'e'.repeat(32));
   assert.equal(await page.evaluate(()=>Object.values(trackedJobs).filter(j=>j.machine===currentMachine&&j.threadId===selectedThread.id&&j.text==='source machine held response').length),0);
   child.stdin.write(JSON.stringify({op:'fail',job:accepted.job_id})+'\n');await next();
   await page.evaluate(()=>pollTrackedJobs());
   assert.equal(await page.locator('#reply').inputValue(),'new device unsent draft','old source job failure must not restore over new-device draft');
   if((await page.locator('#live').innerText()).includes('synthetic queued failure '+accepted.job_id))console.error('source-switch diagnostic',await page.evaluate(id=>({machine:currentMachine,epoch:machineEpoch,thread:selectedThread?{id:selectedThread.id,machine:selectedThread._machine}:null,machines,selectedMachines:[...selectedMachines],job:trackedJobs[id],live:document.getElementById('live').textContent}),accepted.job_id));
   const finalSource=await page.evaluate(()=>({machine:currentMachine,live:document.getElementById('live').textContent}));assert.equal(finalSource.machine,'host/other-device','fixture remains on the registered second source');assert(!finalSource.live.includes('synthetic queued failure '+accepted.job_id));

   await page.unrouteAll({behavior:'wait'});await context.close();
  }
  // A genuine bridge rejection keeps the original draft and image for correction/retry.
  for(const confirm of [false,true]){
   const context=await browser.newContext({viewport:{width:390,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage();page.setDefaultTimeout(8000);
   await page.addInitScript(({confirm,provider})=>{localStorage.setItem('workanywhere-provider',provider);localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast')},{confirm,provider});
   await page.goto(base+(provider==='codex'?'?codex=1':''));await openFixtureThread(page,'hello');
   await page.evaluate(confirm=>{if(accountPreferences)accountPreferences={...accountPreferences,sendMode:confirm?'confirm':'fast'};localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast');refreshComposerMode()},confirm);assert.equal(await page.evaluate(()=>fastMode()),!confirm);
   await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'reject.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
   await page.waitForFunction(()=>composerImages()[0]?.data);await page.locator('#reply').fill('keep rejected draft');
   // Corrupt the outgoing bytes only, leaving the legitimate local draft intact.
   await page.route(/\/turns(?:\?|$)/,route=>{const body=route.request().postDataJSON();body.images[0].data='data:image/png;base64,bm90LWFuLWltYWdl';return route.continue({postData:JSON.stringify(body)})});
   const response=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/turns'));
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
   assert.equal((await response).status(),400);
   await page.waitForFunction(()=>!directBusy&&!document.getElementById('confirmSend').disabled);
   assert((await page.locator('body').innerText()).includes('发送失败'));
   assert.equal(await page.locator('#reply').inputValue(),'keep rejected draft');assert.equal(await page.evaluate(()=>composerImages().length),1);
   await page.waitForFunction(()=>accountPreferencesUser&&composerImages()[0]?.stored);assert.equal(await page.evaluate(()=>draftAssetStore.list(draftDiskScope(imageDraftKey())).then(rows=>rows.length)),1,'HTTP rejection preserves the persistent original');
   await page.unrouteAll({behavior:'wait'});await context.close();
  }
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage();page.setDefaultTimeout(8000);
   await page.addInitScript(provider=>localStorage.setItem('workanywhere-provider',provider),provider);
   await page.goto(base+(provider==='codex'?'?codex=1':''));await page.locator('.thread').first().waitFor();
   if(await page.locator('#quickReply').isHidden())await page.click('#quickChatToggle');
   await page.locator('#quickReply').fill('ordinary chat acknowledged '+width);
   await page.evaluate(()=>{window.originalStorageSet=Storage.prototype.setItem;Storage.prototype.setItem=function(key,value){if(key.startsWith('working996-job')||key==='workanywhere-tracked-jobs')throw new DOMException('synthetic storage fault','QuotaExceededError');return window.originalStorageSet.call(this,key,value)}});
   const response=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/quick-chat'));
   await page.click('#quickSend');const received=await response;assert.equal(received.status(),202,await received.text());const accepted=await received.json();
   await page.waitForFunction(()=>!quickChatBusy);
   assert.equal(await page.locator('#quickReply').inputValue(),'');assert(!(await page.locator('body').innerText()).includes('发送失败'));
   assert.equal(await page.evaluate(id=>trackedJobs[id].threadId,accepted.job_id),accepted.thread_id);
   child.stdin.write(JSON.stringify({op:'settle'})+'\n');await next();
   await page.unrouteAll({behavior:'wait'});await context.close();
  }
  // Server accepted, but its response body was lost: report uncertainty, never retry automatically.
  for(const confirm of [false,true]){
   const context=await browser.newContext({viewport:{width:390,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage();page.setDefaultTimeout(8000);
   await page.addInitScript(provider=>localStorage.setItem('workanywhere-provider',provider),provider);
   await page.goto(base+(provider==='codex'?'?codex=1':''));await openFixtureThread(page,'hello');
   await page.evaluate(confirm=>{if(accountPreferences)accountPreferences={...accountPreferences,sendMode:confirm?'confirm':'fast'};localStorage.setItem('workanywhere-send-mode',confirm?'confirm':'fast')},confirm);
   await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'uncertain.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
   await page.waitForFunction(()=>accountPreferencesUser&&composerImages()[0]?.data&&composerImages()[0]?.stored);
   await page.locator('#reply').fill('lost response body');let posts=0,accepted;
   await page.route(/\/turns(?:\?|$)/,async route=>{posts++;const response=await route.fetch();accepted=await response.json();await route.fulfill({status:202,contentType:'application/json',body:'{"broken"'})});
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
   await page.waitForFunction(()=>!directBusy&&!document.getElementById('confirmSend').disabled);
   assert((await page.locator('body').innerText()).includes('发送状态未确认'));assert.equal(await page.locator('#reply').inputValue(),'lost response body');assert.equal(posts,1);
   assert.equal(await page.evaluate(()=>composerImages().length),1);assert.equal(await page.evaluate(()=>draftAssetStore.list(draftDiskScope(imageDraftKey())).then(rows=>rows.length)),1,'uncertain ACK cannot delete the only local original');
   assert.equal((await context.request.get(base+'/api/codex/jobs/'+accepted.job_id+'?machine=host')).status(),200);
   await page.unrouteAll({behavior:'wait'});await context.close();
  }
  console.log('PASS actual 202/storage faults/asset recovery/source switch, direct-confirm/quick-chat, 400 preservation and lost ACK uncertainty; no duplicate POST or models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
