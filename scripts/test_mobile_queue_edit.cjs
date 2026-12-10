// Real isolated API/relay/bridge queues. Synthetic catalog/completion; no models or real accounts.
const {spawn}=require('child_process'),readline=require('readline'),fs=require('fs'),assert=require('assert'),crypto=require('crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const desktop=process.env.ASSET_BACKEND==='desktop';
 const standalone=process.env.ASSET_BACKEND==='gemini-standalone';
 const gemini=standalone||process.env.ASSET_BACKEND==='gemini';
 const child=spawn(process.env.PYTHON||'python',['-u',standalone?'scripts/test_gemini_standalone_attachments.py':gemini?'scripts/test_gemini_queue_edit.py':desktop?'scripts/test_desktop_structured_attachments.py':'scripts/test_attachment_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,ASSET_BACKEND:gemini?'gemini':desktop?'desktop':'codex'}});
 let stderr='';child.stderr.on('data',data=>stderr+=data);let browser;
 const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr)),15000);readline.createInterface({input:child.stdout}).once('line',line=>{clearTimeout(timer);resolve(JSON.parse(line))})});
 try{
  const base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true,sameSite:'Lax'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',error=>errors.push(error.message));
   await page.addInitScript(provider=>localStorage.setItem('workanywhere-provider',provider),gemini?'gemini':'codex');
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   const turns=base+'/api/codex/threads/'+fixture.thread+'/turns?machine=host';
   const aid=crypto.randomBytes(16).toString('hex'),original='  原始排队文字 '+width+'\n第二行  ';
   const submitted=await context.request.post(turns,{data:{confirmed:true,mode:'queue',text:original,images:[{id:aid,name:'保留图片.png',data:'data:image/png;base64,'+fixture.png}]}});
   assert.equal(submitted.status(),202);const accepted=await submitted.json(),jid=accepted.job_id;
   const editURL=base+'/api/codex/jobs/'+jid+'/edit?machine=host';
   const read=async()=>{const response=await context.request.get(editURL);assert.equal(response.status(),200);return response.json()};
   await page.reload();const row=page.locator('[data-job-id="'+jid+'"]'),entry=row.locator('.queued-instruction-text');await entry.waitFor();
   await page.locator('#reply').fill('未发送的输入草稿');
   await entry.focus();await page.keyboard.press('Enter');await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);
   assert.equal(await page.locator('#queueEditText').inputValue(),original);
   assert((await page.locator('#queueEditTarget').innerText()).includes('1 个附件'));
   await page.locator('#queueEditText').fill('不应保存');await page.click('#queueEditCancel');
   assert.equal((await read()).text,original);assert.equal(await page.locator('#reply').inputValue(),'未发送的输入草稿');
   await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);await page.keyboard.press('Escape');
   assert.equal((await read()).version,0);
   const changed='  已保存的新正文 '+width+'  ';
   await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);await page.locator('#queueEditText').fill(changed);
   let posts=0,release;const gate=new Promise(resolve=>release=resolve);
   const delayed='**/api/codex/jobs/'+jid+'/edit*';
   await page.route(delayed,async route=>{if(route.request().method()!=='POST')return route.continue();posts++;const response=await route.fetch();await gate;await route.fulfill({response})});
   await page.click('#queueEditSave');await page.waitForFunction(()=>document.querySelector('#queueEditSave').disabled);assert(await page.locator('#queueEditCancel').isDisabled());
   await page.keyboard.press('Escape');assert(await page.locator('#queueEditDialog').evaluate(dialog=>dialog.open));
   release();await page.waitForFunction(()=>!document.querySelector('#queueEditDialog').open);await page.unroute(delayed);
   assert.equal(posts,1);assert.equal((await read()).text,changed);assert.equal((await read()).version,1);
   assert.equal((await read()).attachments[0].id,aid);await page.waitForFunction(({jid,text})=>document.querySelector('[data-job-id="'+jid+'"] .queued-instruction-text')?.textContent===text,{jid,text:changed});
   await page.reload();await entry.waitFor();assert.equal(await entry.textContent(),changed);
   await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);
   const external=await context.request.post(editURL,{data:{thread_id:fixture.thread,version:1,text:'另一页面已更新'}});assert.equal(external.status(),200);
   await page.locator('#queueEditText').fill('我的未保存冲突草稿');await page.click('#queueEditSave');
   await page.waitForFunction(()=>document.querySelector('#queueEditError').textContent.includes('文字已保留'));
   assert.equal(await page.locator('#queueEditText').inputValue(),'我的未保存冲突草稿');assert.equal((await read()).text,'另一页面已更新');
   assert(await page.locator('#queueEditSave').isDisabled());await page.click('#queueEditReload');
   await page.waitForFunction(()=>!document.querySelector('#queueEditSave').disabled);
   assert((await page.locator('#queueEditLatest').innerText()).includes('另一页面已更新'));
   assert.equal(await page.locator('#queueEditText').inputValue(),'我的未保存冲突草稿');
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/queue-edit-'+(standalone?'gemini-standalone-':gemini?'gemini-':desktop?'desktop-':'cli-')+width+'.png',animations:'disabled'})}
   const bounds=await page.locator('#queueEditDialog').boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1&&bounds.y>=0&&bounds.y+bounds.height<=901);
   await page.click('#queueEditSave');await page.waitForFunction(()=>!document.querySelector('#queueEditDialog').open);
   assert.equal((await read()).text,'我的未保存冲突草稿');await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);
   // Execute the real mutation but lose its response. The UI must read back, not submit twice.
   let lost=0;
   await page.route(delayed,async route=>{if(route.request().method()!=='POST')return route.continue();lost++;await route.fetch();await route.abort('connectionreset')});
   await page.locator('#queueEditText').fill('响应丢失后核对成功');await page.click('#queueEditSave');
   await page.waitForFunction(()=>!document.querySelector('#queueEditDialog').open);await page.unroute(delayed);assert.equal(lost,1);assert.equal((await read()).version,4);
   await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);
   await page.route(delayed,route=>route.request().method()==='POST'?route.fulfill({status:503,json:{error:'synthetic save failure'}}):route.continue());
   await page.locator('#queueEditText').fill('失败时保留');await page.click('#queueEditSave');await page.waitForFunction(()=>document.querySelector('#queueEditError').textContent.includes('文字已保留'));
   assert.equal(await page.locator('#queueEditText').inputValue(),'失败时保留');assert.equal((await read()).version,4);await page.unroute(delayed);
   await page.click('#queueEditSave');await page.waitForFunction(()=>!document.querySelector('#queueEditDialog').open);assert.equal((await read()).version,5);
   // Controlled background navigation while reads/writes are in flight cannot adopt another context.
   for(const method of ['GET','POST']){
    let unblock,seen;const waiting=new Promise(resolve=>unblock=resolve),intercepted=new Promise(resolve=>seen=resolve);
    await page.route(delayed,async route=>{if(route.request().method()!==method)return route.continue();const response=await route.fetch();seen();await waiting;await route.fulfill({response})});
    if(method==='POST'){
     await entry.click();await page.waitForFunction(()=>!document.querySelector('#queueEditText').disabled);await page.locator('#queueEditText').fill('原目标保存，不能污染新会话');await page.click('#queueEditSave');
    }else await entry.click();
    await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('context-race request was not observed')),7000);intercepted.then(()=>{clearTimeout(timer);resolve()})});
    await page.evaluate(()=>{window.queueTestOriginal=selectedThread;window.queueTestEpoch=machineEpoch;selectedThread={...selectedThread,id:'different-context'};machineEpoch++});
    unblock();await page.waitForFunction(()=>document.querySelector('#queueEditError').textContent.includes('会话')&&!document.querySelector('#queueEditCancel').disabled);
    assert.equal(await page.evaluate(()=>selectedThread.id),'different-context');
    if(method==='POST')assert.equal(await page.locator('#queueEditText').inputValue(),'原目标保存，不能污染新会话');
    else assert.equal(await page.locator('#queueEditText').inputValue(),'');
    await page.unroute(delayed);await page.click('#queueEditCancel');
    await page.evaluate(()=>{selectedThread=window.queueTestOriginal;machineEpoch=window.queueTestEpoch});
   }
   // Cancelling a still-loading editor and reopening it must discard the old read.
   let releaseOldRead,oldReadSeen,holdOldRead=true;
   const oldReadGate=new Promise(resolve=>releaseOldRead=resolve),oldReadStarted=new Promise(resolve=>oldReadSeen=resolve);
   await page.route(delayed,async route=>{
    if(route.request().method()!=='GET'||!holdOldRead)return route.continue();
    holdOldRead=false;const response=await route.fetch();oldReadSeen();await oldReadGate;await route.fulfill({response});
   });
   try{
    await entry.click();await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('cancelled editor read was not observed')),7000);oldReadStarted.then(()=>{clearTimeout(timer);resolve()})});
    await page.evaluate(()=>{window.cancelledQueueRead=queueEditState});
    await page.click('#queueEditCancel');assert(!await page.locator('#queueEditDialog').evaluate(dialog=>dialog.open));
    const previous=await read(),newText='取消读取后重新打开的新版本';
    const revised=await context.request.post(editURL,{data:{thread_id:fixture.thread,version:previous.version,text:newText}});
    assert.equal(revised.status(),200);const next=await revised.json();
    await entry.click();await page.waitForFunction(text=>document.querySelector('#queueEditText').value===text&&!document.querySelector('#queueEditText').disabled,newText);
    releaseOldRead();await page.waitForFunction(()=>window.cancelledQueueRead.loading===false);
    assert.equal(await page.locator('#queueEditText').inputValue(),newText,'late cancelled read does not restore stale text');
    assert.equal(await page.evaluate(()=>queueEditState.version),next.version,'new editor retains the fresh optimistic version');
    await page.click('#queueEditCancel');
   }finally{releaseOldRead();await page.unroute(delayed)}
   await page.evaluate(()=>selectedThread.can_edit_queued=false);await entry.click();
   assert(!await page.locator('#queueEditDialog').evaluate(dialog=>dialog.open));assert((await page.locator('#composeError').innerText()).includes('不支持编辑'));
   await page.evaluate(()=>selectedThread.can_edit_queued=true);
   // Cancel remains a separate action and never opens the editor.
   await row.locator('[data-action="cancel"]').click();await row.waitFor({state:'hidden'});assert(!await page.locator('#queueEditDialog').evaluate(dialog=>dialog.open));
   if(gemini){
    const finished=await context.request.post(turns,{data:{confirmed:true,mode:'queue',text:'已完成图片原文',images:[{id:aid,name:'保留图片.png',data:'data:image/png;base64,'+fixture.png}]}});
    assert.equal(finished.status(),202);const job=await finished.json();
    child.stdin.write(JSON.stringify({op:'complete',job:job.job_id})+'\n');
    await page.reload();await page.waitForFunction(aid=>Array.from(document.images).some(img=>img.src.includes('/attachments/'+aid)&&img.naturalWidth===320),aid);
    const message=page.locator('[data-message-id="'+job.job_id+':user"]');
    assert.equal(await message.locator('.message-body').innerText(),'已完成图片原文');
    assert(!(await message.innerText()).includes('文件工具'),'history omits internal delivery explanation');
    if(process.env.TEST_SCREENSHOTS)await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/gemini-'+(standalone?'standalone-':'')+'structured-history-'+width+'.png',fullPage:true});
   }
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS queue edit real HTTP '+(standalone?'standalone Gemini':gemini?'Gemini':desktop?'desktop':'CLI')+' 1280/390: save/cancel/Esc, persistence, '+(gemini?'plain text':'assets')+', conflict, single-save, lost-response and cancelled loading/reopen recovery');
 }catch(error){console.error(stderr.slice(-2500));throw error}
 finally{if(browser)await browser.close();child.stdin.end('{"op":"stop"}\n');await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})})}
})().catch(error=>{console.error(error);process.exitCode=1});
