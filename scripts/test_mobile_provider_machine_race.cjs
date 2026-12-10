// Current HTML; synthetic HTTP catalog/send boundaries. No real/model messages.
const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const targetProvider=process.env.TARGET_PROVIDER||'claude';
assert(['claude','gemini'].includes(targetProvider),'supported synthetic target provider');
const targetLabel=targetProvider==='claude'?'Claude Code':'Gemini';
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
 try{
  for(const width of [1280,390])for(const lateStatus of [200,404]){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(7000);
   const errors=[],goals=[],posts=[];let releaseGoal;
   page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.EventSource=class extends EventTarget{close(){}}});
   await page.route('**/*',async route=>{
    const request=route.request(),url=new URL(request.url()),path=url.pathname,machine=url.searchParams.get('machine')||'a',provider=machine==='b'?targetProvider:'codex';
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
    if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
    if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',desktop_ui:true,machine,machines:[{id:'a',label:'Desk A'},{id:'b',label:'Desk B'}],providers:[{id:'codex',ready:true},{id:targetProvider,ready:true}],projects:[{id:'project-'+machine,name:'Project '+machine.toUpperCase(),provider,threads:[{id:tid,title:'Same UUID '+machine.toUpperCase(),provider,model:provider+'-test',status:{type:'idle'}}]}]}});
    if(path==='/api/preferences')return route.fulfill({json:{user:'alice',revision:1,settings:{theme:'gemini-light',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}});
    if(path==='/api/codex/models')return route.fulfill({json:{models:['codex',targetProvider].map(provider=>({id:provider+'-test',name:provider+' model',provider}))}});
    if(path.endsWith('/goal')){
     goals.push({machine,url:request.url()});
     if(!releaseGoal)await new Promise(resolve=>releaseGoal=resolve);
     return route.fulfill({status:lateStatus,json:lateStatus===200?{goal:{objective:'LATE A ONLY',status:'paused'},runtime:{running:false}}:{error:'LATE A Not found'}});
    }
    if(path.endsWith('/turns')){posts.push({url:request.url(),body:request.postDataJSON()});return route.fulfill({status:400,json:{error:'合成路由拒绝；无模型调用'}})}
    if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'answer-'+machine,role:'assistant',text:'History '+machine}],next_cursor:null}});
    return route.fulfill({json:{}});
   });
   try{
    await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>accountPreferencesUser==='alice');
    const open=async letter=>{if(await page.locator('#back').isVisible())await page.locator('#back').click();const machineButton=page.locator('#machineSwitch [data-machine="'+(letter==='B'?'b':'a')+'"]');if(await machineButton.getAttribute('aria-pressed')==='false')await machineButton.click();const filter=page.locator('#providerSwitch [data-provider="'+(letter==='B'?targetProvider:'codex')+'"]');if(await filter.getAttribute('aria-pressed')==='false')await filter.click();await page.locator('#sessionSearch').fill('Same UUID '+letter);await page.locator('.thread:visible').filter({hasText:'Same UUID '+letter}).first().click()};
    await open('A');await page.waitForFunction(()=>selectedThread?.provider==='codex');
    for(let n=0;!releaseGoal&&n<100;n++)await page.waitForTimeout(20);
    assert(releaseGoal,'old A Goal request must actually be pending');
    await page.locator('#reply').fill('A draft remains private');
    try{await open('B')}catch(e){console.error(await page.evaluate(()=>({currentMachine,projects:projects.map(p=>({provider:p.provider,m:p._machine,t:p.threads})),machines,selected:[...selectedProviders],shown:document.getElementById('machineSwitch').innerHTML})));throw e}await page.waitForFunction(provider=>selectedThread?.provider===provider,targetProvider);
    assert.match(await page.locator('#threadProject').innerText(),/Desk B/);
    assert.equal(await page.locator('#reply').inputValue(),'');
    await page.locator('#reply').fill('B draft remains private');
    const oldResponse=page.waitForResponse(r=>r.url().includes('/goal')&&r.status()===lateStatus);releaseGoal();await oldResponse;
    await page.waitForTimeout(150);
    assert.equal(await page.locator('#goalCard').isVisible(),false);
    assert.equal(await page.locator('#messages').innerText().then(t=>t.includes('History a')),false,'A history must never appear under B identity');
    assert(!await page.locator('#threadActivity').innerText().then(t=>t.includes('LATE A')||t.includes('目标状态')));
    assert.equal(await page.locator('#modelSelect').inputValue(),targetProvider+'-test');
    await page.locator('.bubble.assistant > .role').filter({hasText:targetLabel}).first().waitFor();
    await page.locator('#send').click();if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmSend').click();
    await page.waitForFunction(()=>document.querySelector('#composeError').textContent.includes('合成路由')||document.querySelector('#rewriteError').textContent.includes('合成路由'));
    assert.equal(posts.length,1);assert.equal(new URL(posts[0].url).searchParams.get('machine'),'b');assert(posts[0].url.includes('/threads/'+tid+'/turns'));assert.equal(posts[0].body.model,targetProvider+'-test');
    assert(goals.every(r=>r.machine==='a'),'same UUID on Claude B must never request Codex Goal');
    if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmBack').click();
    fs.mkdirSync('artifacts/provider-machine-race',{recursive:true});await page.screenshot({path:`artifacts/provider-machine-race/${targetProvider}-${width}-${lateStatus}.png`});
    await open('A');assert.match(await page.locator('#threadProject').innerText(),/Desk A/);assert.equal(await page.locator('#reply').inputValue(),'A draft remains private');
    await open('B');assert.match(await page.locator('#threadProject').innerText(),/Desk B/);assert.equal(await page.locator('#reply').inputValue(),'B draft remains private');
    // Persist a valid-looking foreign-account row with this exact UUID. It must
    // never flash during boot or suppress the authenticated source history.
    await page.evaluate(async id=>{
     const db=await threadDb();await new Promise((resolve,reject)=>{const tx=db.transaction('threads','readwrite');
      tx.objectStore('threads').put({id,cacheMachine:'b',cacheUser:'bob',messages:[{id:'foreign-secret',role:'assistant',text:'FOREIGN ACCOUNT SECRET'}],nextCursor:null,updatedAt:Date.now(),rev:0,usedAt:Date.now()});tx.oncomplete=resolve;tx.onerror=reject});
     for(const key of Object.keys(localStorage))if(key.startsWith('workanywhere-swr-thread'))localStorage.removeItem(key);
    },tid);
    await page.addInitScript(()=>{window.foreignHistoryObserved=false;new MutationObserver(()=>{if(document.getElementById('messages')?.textContent.includes('FOREIGN ACCOUNT SECRET'))window.foreignHistoryObserved=true}).observe(document,{subtree:true,childList:true,characterData:true})});
    await page.reload();await page.waitForFunction(()=>accountPreferencesUser==='alice');await open('B');await page.waitForFunction(()=>document.getElementById('messages').textContent.includes('History b'));
    assert.equal(await page.locator('#messages').innerText().then(t=>t.includes('History a')),false,'persisted history must retain machine identity after reload');
    assert.match(await page.locator('#threadProject').innerText(),/Desk B/);
    assert.equal(await page.evaluate(()=>window.foreignHistoryObserved),false,'foreign IndexedDB row must never flash during boot');
    assert(!await page.locator('#messages').innerText().then(t=>t.includes('FOREIGN ACCOUNT SECRET')));
    assert.deepEqual(errors,[]);
   }finally{releaseGoal?.();await context.close()}
  }
  console.log('PASS same UUID A/Codex to B/'+targetProvider+', old Goal 200/404, visible machine identity and captured send target, drafts at 1280/390; synthetic boundaries, no native/model sends');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
