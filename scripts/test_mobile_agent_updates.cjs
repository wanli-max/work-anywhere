const fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[],posts=[];
  page.setDefaultTimeout(6000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  const machines=[{id:'217',label:'实验室服务器'},{id:'team',label:'共享机器',shared:true}];
  let state={
   claude:{provider:'claude',currentVersion:'2.1.301',latestVersion:'2.1.358',updateAvailable:true,checking:false,checkedAt:1766721600,upgrade:{state:'idle'}},
   codex:{provider:'codex',currentVersion:'0.180.0',latestVersion:'0.180.0',updateAvailable:false,checking:false,checkedAt:1766721600,upgrade:{state:'idle'}},
   gemini:{provider:'gemini',currentVersion:'1.6.1',latestVersion:'1.6.4',updateAvailable:true,checking:false,checkedAt:1766721600,upgrade:{state:'idle'}},
  };
  let pollCount=0;
  const payload=()=>({
   supported:true,canUpgrade:true,
   updateAvailable:Object.values(state).some(p=>p.updateAvailable),
   availableProviders:Object.values(state).filter(p=>p.updateAvailable).map(p=>p.provider),
   providers:state,
  });
  await page.route('**/*',async route=>{
   const req=route.request(),url=new URL(req.url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path.includes('markdown-it'))return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path.endsWith('/projects'))return route.fulfill({json:{provider:'multi',machine,machines,
    providers:['codex','claude','gemini'].map(id=>({id,ready:true})),projects:[]}});
   if(path.endsWith('/usage'))return route.fulfill({json:{usageByProvider:{},accounts:{providers:{}},agentUpdates:machine==='team'?{supported:false,canUpgrade:false,providers:{}}:payload()}});
   if(path.endsWith('/agent-updates')){
    if(req.method()==='POST'){
     const body=req.postDataJSON();
     posts.push([machine,body]);
     if(body.action==='upgrade'&&body.confirmed===true){
      state[body.provider].upgrade={state:'upgrading',id:'a'.repeat(32),note:'正在后台升级，新任务完成后生效…'};
      pollCount=0;
     }else if(body.action==='cancel'){
      state[body.provider].upgrade={state:'cancelled',id:'a'.repeat(32),note:'已取消后台升级'};
     }
     return route.fulfill({json:payload()});
    }
    if(state.claude.upgrade.state==='upgrading'&&++pollCount>=1){
     state.claude={...state.claude,currentVersion:'2.1.358',updateAvailable:false,upgrade:{state:'succeeded',id:'a'.repeat(32),toVersion:'2.1.358',note:'已升级到 2.1.358，新任务将使用新版本'}};
    }
    return route.fulfill({json:payload()});
   }
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');
  await page.waitForFunction(()=>machines.length===2);
  await page.evaluate(async()=>{$('composerWrap').classList.remove('hidden');await loadUsage(true)});
  await page.waitForSelector('#agentUpdateNotice:visible');
  assert(await page.isVisible('#settingsUpdateDot'));
  await page.click('#agentUpdateNoticeButton');
  await page.waitForSelector('#agentUpdatesDialog[open]');
  await page.waitForSelector('#agentUpdateRows [data-provider="claude"] button');
  assert.equal(posts.length,0,'opening dialog must never start an upgrade');
  await page.click('#agentUpdateRows [data-provider="claude"] button');
  await page.waitForSelector('#agentUpgradeConfirm:visible');
  assert.equal(posts.length,0,'clicking upgrade must require explicit confirmation');
  await page.click('#agentUpgradeConfirmOk');
  await page.waitForFunction(()=>document.querySelector('#agentUpdateRows [data-provider="claude"]').dataset.state==='succeeded');
  assert.equal(posts.length,1);
  assert.deepEqual(posts[0][1],{action:'upgrade',provider:'claude',confirmed:true});
  await page.selectOption('#agentUpdateMachine','team');
  await page.waitForFunction(()=>document.querySelector('#agentUpdatesStatus').textContent.includes('设备所有者'));
  assert.equal(await page.locator('#agentUpdateRows button').count(),0);
  assert.deepEqual(errors,[]);
  console.log('PASS: agent version notice, confirmation gate, background upgrade polling, and owner-only guard');
 }finally{await browser.close()}
})();
