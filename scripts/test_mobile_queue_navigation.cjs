// Actual visible navigation against temporary API/relay/desktop queues.
// Catalog, offline machine and native IPC are synthetic; no real model or account.
const {spawn}=require('node:child_process'),readline=require('node:readline');
const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
function gate(){let release;return {wait:new Promise(resolve=>release=resolve),release:()=>release()}}
async function bounded(promise,label){let timer;try{return await Promise.race([promise,new Promise((_,reject)=>timer=setTimeout(()=>reject(new Error(label)),8000))])}finally{clearTimeout(timer)}}
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_desktop_structured_attachments.py','--browser-fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,QUEUE_NAVIGATION_TEST:'1'}});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 try{
  const fixture=await bounded(new Promise(resolve=>readline.createInterface({input:child.stdout}).once('line',line=>resolve(JSON.parse(line)))),'fixture startup');
  const base='http://127.0.0.1:'+fixture.port,results=[];
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [1280,390])for(const destination of ['thread','machine']){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(7000);
   const errors=[];page.on('pageerror',e=>errors.push(e.message));
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const hold=gate(),observed=gate(),settled=gate();let held=false,outcome='response';
   try{
    await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
    const turns=base+'/api/codex/threads/'+fixture.thread+'/turns?machine=host';
    const admitted=await context.request.post(turns,{data:{confirmed:true,mode:'queue',text:'Original navigation queue '+width+' '+destination}});
    assert.equal(admitted.status(),202);const job=await admitted.json();
    await page.reload();const row=page.locator('[data-job-id="'+job.job_id+'"]');await row.waitFor();
    const pattern='**/api/codex/jobs/'+job.job_id+'/edit*';
    // A saving modal must block ordinary navigation clicks until its receipt settles.
    const navigationControl=width<700?page.locator('#back'):page.locator('#machineSwitch button[data-machine="host"]');
    assert(await navigationControl.isVisible(),'navigation control exists before the modal');
    await row.locator('.queued-instruction-text').click();
    await page.waitForFunction(()=>!document.getElementById('queueEditText').disabled);
    const savedText='Original navigation queue '+width+' '+destination+' saved';
    await page.locator('#queueEditText').fill(savedText);
    const saveHold=gate(),saveObserved=gate(),saveSettled=gate();
    const saveRoute=async route=>{
     if(route.request().method()!=='POST')return route.continue();
     try{const response=await route.fetch();saveObserved.release();await saveHold.wait;await route.fulfill({response})}finally{saveSettled.release()}
    };
    await page.route(pattern,saveRoute);
    try{
     await page.locator('#queueEditSave').click();await bounded(saveObserved.wait,'save observation');
     await assert.rejects(()=>navigationControl.click({timeout:500}),/Timeout/,'modal blocks normal pointer navigation during save');
     assert.equal(await page.evaluate(()=>selectedThread.id),fixture.thread);
     assert.equal(await page.locator('#queueEditDialog').evaluate(n=>n.open),true);
     saveHold.release();await bounded(saveSettled.wait,'save receipt');
     await page.waitForFunction(()=>!document.getElementById('queueEditDialog').open);
    }finally{saveHold.release();await page.unroute(pattern,saveRoute)}
    await page.route(pattern,async route=>{
     if(route.request().method()!=='GET'||held)return route.continue();held=true;
     try{const response=await route.fetch();observed.release();await hold.wait;await route.fulfill({response})}
     catch(error){if(!route.request().failure())throw error;outcome='aborted'}finally{settled.release()}
    });
    await row.locator('.queued-instruction-text').click();await bounded(observed.wait,'queue read observation');
    // Keep a reference for an observation barrier; navigation itself uses only UI actions.
    await page.evaluate(()=>{window.navigationOldRead=queueEditState});
    await page.locator('#queueEditCancel').click();
    if(width<700)await page.locator('#back').click();
    if(destination==='thread'){
     await page.getByRole('searchbox',{name:'搜索会话或项目',exact:true}).fill('Other isolated conversation');
     await page.locator('.thread').filter({hasText:'Other isolated conversation'}).first().click();
     await page.waitForFunction(()=>document.getElementById('threadTitle').textContent==='Other isolated conversation');
     await page.locator('#reply').fill('New conversation draft');
    }else{
     // Drop the current machine from the visible multi-select, leaving the offline machine.
     await page.locator('#machineSwitch button[data-machine="host"]').click();
     await page.waitForFunction(()=>currentMachine==='other'&&selectedThread===null);
     await page.locator('#quickReply').fill('Other machine draft');
    }
    hold.release();await bounded(settled.wait,'old response settlement');
    await page.waitForFunction(()=>window.navigationOldRead.loading===false);
    assert.equal(await page.locator('#queueEditDialog').evaluate(n=>n.open),false);
    assert.equal(await page.locator('[data-job-id="'+job.job_id+'"]').count(),0,'old queue row does not enter new context');
    if(destination==='thread'){
     assert.equal(await page.locator('#threadTitle').innerText(),'Other isolated conversation');
     assert.equal(await page.locator('#reply').inputValue(),'New conversation draft');
     assert.match(await page.locator('#messages').innerText(),/Independent navigation fixture/);
    }else{
     assert.equal(await page.locator('#quickReply').inputValue(),'Other machine draft');
     assert.equal(await page.locator('#machineSwitch button[data-machine="host"]').getAttribute('aria-pressed'),'false');
    }
    const check=await context.request.get(base+'/api/codex/jobs/'+job.job_id+'/edit?machine=host');
    assert.equal(check.status(),200);const original=await check.json();assert.equal(original.version,1);assert.equal(original.text,savedText);
    assert.deepEqual(errors,[]);
    fs.mkdirSync('artifacts/queue-navigation',{recursive:true});await page.screenshot({path:'artifacts/queue-navigation/'+destination+'-'+width+'.png'});
    results.push({width,destination,outcome,savingNavigationBlocked:true,oldJobUnchangedAfterNavigation:true,newDraftPreserved:true});
   }finally{hold.release();await context.close()}
  }
  fs.writeFileSync('artifacts/queue-navigation/result.json',JSON.stringify({results,models:0,visibleNavigation:true,syntheticCatalogAndIPC:true},null,2));
  console.log('PASS visible thread/machine navigation at 1280/390 after cancelling pending queue read: saving modal blocks navigation; late reads preserve new drafts and original job');
 }catch(error){console.error(stderr.slice(-1500));throw error}
 finally{if(browser)await browser.close();const done=new Promise(resolve=>child.once('exit',resolve));child.stdin.end('{"op":"stop"}\n');if(child.exitCode===null)await bounded(done,'fixture stop')}
})().catch(error=>{console.error(error);process.exitCode=1});
