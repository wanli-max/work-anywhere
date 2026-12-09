const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[],reads=[];
  let mode='normal',delayed,release,loading=0;
  page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  const accounts=machine=>({experimental:true,providers:{
   codex:{state:'ready',identity:machine+'@example.com',plan:'ChatGPT Pro',source:'Codex 登录信息',checkedAt:1800000000},
   claude:{state:'ready',identity:'claude@example.com',plan:'Claude Max',checkedAt:1800000000},
   gemini:{state:'ready',identity:'google@example.com',source:'Antigravity 本机登录记录',note:'订阅级别未知：当前 Antigravity 未提供此信息',checkedAt:1800000000}
  }});
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path.includes('markdown-it'))return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path.endsWith('/projects'))return route.fulfill({json:{provider:'multi',machine:'217',machines:[{id:'217',label:'服务器 217'},{id:'218',label:'服务器 218'}],providers:[{id:'codex',ready:true},{id:'claude',ready:true},{id:'gemini',ready:true}],projects:[]}});
   if(path.endsWith('/usage')){
    reads.push(machine);
    const thisMode=mode;
    if(thisMode==='delayed'&&machine==='218'){mode='normal';delayed=true;await new Promise(resolve=>release=resolve)}
    if(thisMode==='offline')return route.fulfill({status:503,json:{error:'机器离线'}});
    if(thisMode==='old')return route.fulfill({json:{usageByProvider:{}}});
    const data=accounts(machine);
    if(thisMode==='loading'&&loading++===0)data.providers.codex={state:'loading'};
    if(thisMode==='states')data.providers={codex:{state:'ready',plan:'API 按量计费',note:'API 登录不提供订阅账号邮箱'},claude:{state:'signed_out'}};
    if(thisMode==='unsafe')data.providers.codex={state:'ready',identity:'<img src=x onerror=alert(1)>@example.com',plan:'sci'};
    return route.fulfill({json:{accounts:data,usageByProvider:{}}});
   }
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test');await page.waitForFunction(()=>machines.length===2);
  await page.click('#settingsButton');await page.click('#accountSettings');
  await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('217@example.com'));
  assert.equal(await page.locator('.account-row').count(),3);
  assert.match(await page.locator('#accountRows').innerText(),/Claude Max/);
  assert.match(await page.locator('[data-provider="gemini"].account-row').innerText(),/订阅未知/);
  fs.mkdirSync('artifacts/accounts',{recursive:true});
  for(const width of [320,390,1280])for(const theme of ['gemini-light','gemini-dark','classic','orange']){
   await page.setViewportSize({width,height:844});await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.locator('#accountsDialog').evaluate(d=>Promise.all(d.getAnimations().map(a=>a.finished)));
   const fit=await page.locator('#accountsDialog').evaluate(d=>({overflow:d.scrollWidth>d.clientWidth,screen:document.documentElement.scrollWidth>innerWidth,close:document.querySelector('#accountsClose').getBoundingClientRect().height}));
   assert(!fit.overflow&&!fit.screen&&fit.close>=44,JSON.stringify({width,theme,fit}));
   if(width===390)await page.screenshot({path:'artifacts/accounts/'+theme+'.png',animations:'disabled'});
  }
  await page.selectOption('#accountMachine','218');await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('218@example.com'));
  assert.equal(await page.evaluate(()=>currentMachine),'217','account browsing does not switch the active task machine');
  assert(!await page.locator('#accountRows').innerText().then(s=>s.includes('217@example.com')));
  mode='states';await page.click('#accountsRefresh');await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('API 按量计费'));
  assert.match(await page.locator('[data-provider="claude"].account-row').innerText(),/未登录/);
  assert.match(await page.locator('[data-provider="gemini"].account-row').innerText(),/未接入/);
  mode='old';await page.click('#accountsRefresh');await page.waitForFunction(()=>document.querySelector('#accountsStatus').textContent.includes('尚未提供'));
  assert(!await page.locator('#accountRows').innerText().then(s=>s.includes('@')));
  mode='offline';await page.click('#accountsRefresh');await page.waitForFunction(()=>document.querySelector('#accountsStatus').textContent.includes('机器离线'));
  mode='loading';await page.click('#accountsRefresh');await page.waitForFunction(()=>document.querySelector('[data-provider="codex"].account-row')?.dataset.state==='loading');
  await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('218@example.com'));
  await page.selectOption('#accountMachine','217');await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('217@example.com'));
  mode='delayed';await page.selectOption('#accountMachine','218');while(!delayed)await page.waitForTimeout(10);
  await page.selectOption('#accountMachine','217');await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('217@example.com'));
  release();await page.waitForTimeout(100);assert(!await page.locator('#accountRows').innerText().then(s=>s.includes('218@example.com')));
  mode='unsafe';await page.click('#accountsRefresh');await page.waitForFunction(()=>document.querySelector('#accountRows').textContent.includes('<img'));
  assert.equal(await page.locator('#accountRows img').count(),0,'identity rendered as text');
  assert(!await page.evaluate(()=>JSON.stringify(localStorage)+JSON.stringify(sessionStorage)).then(s=>s.includes('@example.com')),'account identities are not persisted in browser storage');
  await page.keyboard.press('Escape');assert.equal(await page.locator('#accountsDialog').evaluate(e=>e.open),false);
  assert.equal(await page.locator('#accountSettings').evaluate(e=>e===document.activeElement),true);
  assert.deepEqual(errors,[]);console.log('PASS: accounts, subscription levels, machine isolation, loading, offline, old bridge, API and signed-out states, safe rendering, four themes');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
