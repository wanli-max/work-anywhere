// Uses the actual acceptance gateway/API/bridge; no route mocking.
const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const info=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
 assert.equal(new URL(info.url).hostname,'127.0.0.1');assert.equal(info.modelWorker,'disabled');
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 const contexts=[],errors=[];
 async function open(width,user){
  const context=await browser.newContext({viewport:{width,height:900}});contexts.push(context);
  const page=await context.newPage();page.setDefaultTimeout(10000);page.on('pageerror',e=>errors.push(e.message));
  await page.goto(info.appUrl.replace('lab-a',user));await page.waitForSelector('#labBanner');
  await page.waitForFunction(()=>projects.length>0&&!!accountPreferencesUser&&!preferenceBusy);
  const provider=page.locator('#providerSwitch [data-provider="claude"]');if(await provider.isVisible())await provider.click();
  return page;
 }
 async function pick(page,name,value){if(!await page.locator('#settingsDialog').evaluate(e=>e.open))await page.click('#settingsButton');await page.locator(`input[name="${name}"][value="${value}"]`).check();await page.waitForFunction(()=>!preferenceBusy&&!Object.keys(pendingPreferences).length)}
 try{
  const desktop=await open(1280,'lab-a');
  await desktop.getByText('验收会话 lab-machine-a · 可改名/取消队列',{exact:true}).first().click();
  await desktop.waitForSelector('[data-message-id="guide"]');
  if(process.env.ACCEPTANCE_DEEP){
   const first='1'.repeat(32),second='2'.repeat(32);
   await desktop.waitForSelector('#queuedInstructions [data-job-id="'+first+'"]');
   await desktop.fill('#reply','取消时保留这份草稿');
   await desktop.locator('#queuedInstructions [data-job-id="'+first+'"] [data-action="cancel"]').click();
   await desktop.waitForFunction(id=>!document.querySelector('#queuedInstructions [data-job-id="'+id+'"]'),first);
   assert.equal(await desktop.inputValue('#reply'),'取消时保留这份草稿');
   const a=JSON.parse(fs.readFileSync(info.data+'/lab-machine-a/state.json','utf8'));
   const b=JSON.parse(fs.readFileSync(info.data+'/lab-machine-b/state.json','utf8'));
   assert.equal(a.jobs[first].status,'cancelled');assert.equal(a.jobs[first].dropped,true);
   assert.equal(a.jobs[second].status,'waiting');assert.equal(b.jobs[first].status,'waiting');
   await desktop.reload();await desktop.waitForFunction(()=>projects.length>0&&!preferenceBusy);
   if(!await desktop.locator('[data-message-id="guide"]').count())await desktop.getByText('验收会话 lab-machine-a · 可改名/取消队列',{exact:true}).first().click();
   await desktop.waitForSelector('#queuedInstructions [data-job-id="'+second+'"]');
   assert.equal(await desktop.locator('#queuedInstructions [data-job-id="'+first+'"]').count(),0,'cancelled task does not return after refresh');
   const panel=await desktop.request.get(info.url),nonce=(await panel.text()).match(/name="nonce" value="([^"]+)"/)[1];
   assert.equal((await desktop.request.post(info.url+'reset-queue',{form:{nonce}})).status(),200);
  }
  await desktop.click('#renameThread');await desktop.fill('#renameInput','浏览器冒烟 · 中文名称');await desktop.click('#renameSave');
  await desktop.waitForFunction(()=>document.querySelector('#threadTitle').textContent==='浏览器冒烟 · 中文名称');
  await desktop.reload();await desktop.waitForFunction(()=>projects.some(p=>p.threads.some(t=>t.title==='浏览器冒烟 · 中文名称')));
  if(!await desktop.locator('[data-message-id="guide"]').count())await desktop.getByText('浏览器冒烟 · 中文名称',{exact:true}).first().click();
  await desktop.getByRole('link',{name:'项目内 中文文件',exact:true}).click();await desktop.waitForFunction(()=>document.querySelector('#filePreviewBody').textContent.includes('lab-machine-a-3147'));
  await desktop.click('#filePreviewClose');
  await desktop.getByRole('link',{name:'已授权的其他项目',exact:true}).click();await desktop.waitForFunction(()=>document.querySelector('#filePreviewBody').textContent.includes('lab-machine-a-8264'));await desktop.click('#filePreviewClose');
  const phone=await open(390,'lab-a');
  await pick(desktop,'theme','classic');await phone.waitForFunction(()=>document.documentElement.dataset.theme==='classic',{},{timeout:14000});
  await pick(phone,'sendMode','fast');await desktop.evaluate(()=>window.dispatchEvent(new Event('focus')));await desktop.waitForFunction(()=>sendMode()==='fast');
  if(process.env.ACCEPTANCE_DEEP){
   await desktop.context().setOffline(true);
   await desktop.locator('input[name="theme"][value="orange"]').check();
   await desktop.waitForFunction(()=>!preferenceBusy&&pendingPreferences.theme==='orange');
   assert.match(await desktop.locator('#preferenceSyncStatus').innerText(),/失败/);
   assert.equal(await desktop.getAttribute('html','data-theme'),'orange');
   assert.equal(await desktop.evaluate(()=>JSON.parse(localStorage.getItem('workanywhere-preferences-pending')).settings.theme),'orange');
   const before=await phone.evaluate(()=>api('/api/preferences',{machine:null}));
   assert.equal(before.settings.theme,'classic','offline local choice is not falsely saved');
   await pick(phone,'sendMode','confirm');
   await desktop.context().setOffline(false);
   await desktop.waitForFunction(()=>!preferenceBusy&&!Object.keys(pendingPreferences).length&&accountPreferences.theme==='orange');
   const after=await phone.evaluate(()=>api('/api/preferences',{machine:null}));
   assert.equal(after.settings.theme,'orange');assert.equal(after.settings.sendMode,'confirm','reconnection preserves the other device field');
   await phone.evaluate(()=>window.dispatchEvent(new Event('focus')));await phone.waitForFunction(()=>document.documentElement.dataset.theme==='orange');
  }
  const other=await open(390,'lab-b');assert.notEqual(await other.getAttribute('html','data-theme'),await desktop.getAttribute('html','data-theme'));
  await desktop.click('#settingsClose');
  await desktop.click('#renameThread');await desktop.fill('#renameInput','验收会话 lab-machine-a · 可改名/取消队列');await desktop.click('#renameSave');
  await desktop.click('#attachmentAdd');await desktop.click('#attachmentFile');await desktop.locator('#attachmentFileInput').setInputFiles({name:'browser.binary',mimeType:'application/octet-stream',buffer:Buffer.from([0,255,128,66])});
  await desktop.waitForFunction(()=>composerFiles().length===1&&composerFiles()[0].data);
  await desktop.fill('#reply','浏览器真实附件上传冒烟（只入队）');await desktop.click('#send');
  if(await desktop.locator('#confirmDialog').evaluate(e=>e.open))await desktop.click('#confirmSend');
  await desktop.waitForFunction(()=>composerFiles().length===0);
  const disk=JSON.parse(fs.readFileSync(info.data+'/lab-machine-a/state.json','utf8'));
  const uploaded=Object.values(disk.jobs).find(j=>j.input_text.includes('浏览器真实附件上传冒烟'));
  assert(uploaded&&uploaded.status==='waiting');
  const entry=uploaded.input_text.split('\n').find(line=>line.startsWith('{'));assert.deepEqual([...fs.readFileSync(JSON.parse(entry).path)],[0,255,128,66]);
  await desktop.evaluate(async id=>{await api('/api/codex/jobs/'+id+'/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})},uploaded.id);
  await pick(desktop,'theme','gemini-light');await pick(desktop,'sendMode','confirm');await desktop.click('#settingsClose');
  if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await desktop.screenshot({path:process.env.TEST_SCREENSHOTS+'/lab-desktop.png',fullPage:true,animations:'disabled'});await phone.click('#settingsClose');await phone.screenshot({path:process.env.TEST_SCREENSHOTS+'/lab-mobile.png',fullPage:true,animations:'disabled'})}
  assert.deepEqual(errors,[]);
  const result={status:'passed',actualGatewayAPIAndBridge:true,mockedRoutes:false,modelCalls:0,checks:['real UI rename/reload','real disk preview/project grants','two-context account theme/send synchronization','other account isolation','binary picker/send/disk bytes','test changes restored']};
  if(process.env.ACCEPTANCE_DEEP)result.checks.push('visible queue cancel → disk, draft/other job/machine isolation, reload','actual browser offline → pending local preference → online field merge');
  fs.writeFileSync(info.data+'/smoke-browser.json',JSON.stringify(result,null,2));console.log(JSON.stringify(result));
 }finally{for(const context of contexts)await context.close();await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
