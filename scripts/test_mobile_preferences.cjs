const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const browser=process.env.PREVIEW_CDP_URL?await chromium.connectOverCDP(process.env.PREVIEW_CDP_URL):await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 const defaults={theme:'gemini-light',sendMode:'fast',runningSend:'queued',fastDelivery:'queue'};
 const accounts=new Map(),devices=[],errors=[];const tid='11111111-1111-1111-1111-111111111111';
 const state=user=>{if(!accounts.has(user))accounts.set(user,{user,revision:0,settings:{...defaults}});return accounts.get(user)};
 const copy=value=>JSON.parse(JSON.stringify(value));
 async function device(width,user,legacy={}){
  const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(6000);
  const d={context,page,user,offline:false,holdGet:null,holdPost:null,posts:[]};devices.push(d);
  page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(legacy=>{window.EventSource=class extends EventTarget{close(){}};if(!localStorage.getItem('test-preference-seeded')){for(const [key,value] of Object.entries(legacy))localStorage.setItem(key,value);localStorage.setItem('test-preference-seeded','1')}},legacy);
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/login')return route.fulfill({contentType:'text/html',body:'<!doctype html><title>login</title>'});
   if(path==='/api/preferences'){
    if(d.offline)return route.fulfill({status:503,json:{error:'synthetic offline'}});
    const current=state(d.user);
    if(request.method()==='POST'){
     const payload=JSON.parse(request.postData());d.posts.push(copy(payload));
     if(!payload.initialize||!current.revision){current.settings={...current.settings,...payload.settings};current.revision++}
     const response=copy(current);if(d.holdPost){const hold=d.holdPost;d.holdPost=null;hold.started();await hold.wait}
     return route.fulfill({json:response});
    }
    const response=copy(current);if(d.holdGet){const hold=d.holdGet;d.holdGet=null;hold.started();await hold.wait}
    return route.fulfill({json:response});
   }
   if(path==='/api/codex/projects')return route.fulfill({json:{desktop_ui:width>=1000,provider:'multi',device:'test',providers:[{id:'claude',name:'Claude',ready:true}],projects:[{id:'p',provider:'claude',name:'test',root:'/tmp/test',threads:[{id:tid,title:'Test chat',provider:'claude',status:{type:'idle'}}]}]}});
   if(path==='/api/auth/session')return route.fulfill({json:{remembered:true}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await saved(d);return d;
 }
 async function saved(d){await d.page.waitForFunction(()=>!!accountPreferencesUser&&!preferenceBusy&&!Object.keys(pendingPreferences).length)}
 async function pick(d,name,value){if(!await d.page.locator('#settingsDialog').evaluate(e=>e.open))await d.page.click('#settingsButton');await d.page.locator(`input[name="${name}"][value="${value}"]`).check()}
 async function refresh(d){await d.page.evaluate(()=>window.dispatchEvent(new Event('focus')));await saved(d)}
 async function values(d){return d.page.evaluate(()=>({...accountPreferences}))}
 function gate(){let release,started;return {wait:new Promise(r=>release=r),began:new Promise(r=>started=r),release:()=>release(),started:()=>started()}}
 try{
  const desktop=await device(1280,'alice',{'workanywhere-theme':'classic','workanywhere-running-send':'steer','workanywhere-send-mode':'confirm'});
  assert.equal(state('alice').settings.theme,'classic','first account migration preserves this device');
  const phone=await device(390,'alice',{'workanywhere-theme':'orange'});
  assert.deepEqual(await values(phone),await values(desktop),'existing account wins over another device legacy settings');
  await pick(desktop,'theme','gemini-dark');await saved(desktop);
  await phone.page.waitForFunction(()=>document.documentElement.dataset.theme==='gemini-dark',{},{timeout:13000});
  await pick(phone,'sendMode','fast');await saved(phone);await pick(phone,'runningSend','queued');await saved(phone);await refresh(desktop);await pick(desktop,'fastDelivery','immediate');await saved(desktop);await refresh(phone);
  await refresh(desktop);assert.deepEqual(await values(desktop),state('alice').settings);
  await desktop.page.reload();await saved(desktop);assert.deepEqual(await values(desktop),state('alice').settings);
  // A late old GET must not undo a new local pick made while that GET is pending.
  const read=gate();desktop.holdGet=read;await desktop.page.evaluate(()=>void syncAccountPreferences());await read.began;
  await pick(desktop,'theme','orange');assert.equal(await desktop.page.getAttribute('html','data-theme'),'orange');read.release();await saved(desktop);
  assert.equal(state('alice').settings.theme,'orange');
  // A write accepted by the server can answer after another local edit.
  const write=gate();desktop.holdPost=write;await pick(desktop,'theme','classic');
  await write.began;await pick(desktop,'theme','gemini-dark');write.release();await saved(desktop);
  assert.equal(state('alice').settings.theme,'gemini-dark');
  // Offline changes remain local and merge only their fields after recovery.
  desktop.offline=true;await pick(desktop,'theme','orange');await desktop.page.waitForFunction(()=>!preferenceBusy);
  assert.match(await desktop.page.locator('#preferenceSyncStatus').innerText(),/失败/);
  await pick(phone,'runningSend','steer');await saved(phone);
  await desktop.page.reload();await desktop.page.waitForFunction(()=>document.querySelector('#preferenceSyncStatus').textContent.includes('失败'));assert.equal(await desktop.page.getAttribute('html','data-theme'),'orange','offline preference survives reload');
  desktop.offline=false;await desktop.page.evaluate(()=>window.dispatchEvent(new Event('online')));await saved(desktop);
  assert.equal(state('alice').settings.theme,'orange');assert.equal(state('alice').settings.runningSend,'steer');
  await refresh(phone);assert.deepEqual(await values(phone),await values(desktop));
  // User switch in the same browser must not seed the next account with Alice's choices.
  phone.user='bob';await phone.page.reload();await saved(phone);assert.deepEqual(await values(phone),defaults);assert.equal(state('alice').settings.theme,'orange');
  await pick(phone,'theme','classic');await saved(phone);assert.equal(state('alice').settings.theme,'orange');
  phone.user='alice';await phone.page.reload();await saved(phone);assert.deepEqual(await values(phone),state('alice').settings);
  if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});for(const [name,d] of [['desktop',desktop],['mobile',phone]]){if(!await d.page.locator('#settingsDialog').evaluate(e=>e.open))await d.page.click('#settingsButton');await d.page.screenshot({path:process.env.TEST_SCREENSHOTS+'/settings-'+name+'.png',fullPage:true,animations:'disabled'})}}
  assert.deepEqual(errors,[]);if(!await phone.page.locator('#settingsDialog').evaluate(e=>e.open))await phone.page.click('#settingsButton');await phone.page.click('#signOut');await phone.page.waitForURL('**/login');
  assert.equal(await phone.page.evaluate(()=>localStorage.getItem('workanywhere-theme')),null,'account local mirror cleared on logout');
  assert.equal(state('alice').settings.theme,'orange','logout preserves server settings');
  assert.deepEqual(errors,[]);console.log('PASS: independent desktop/mobile account migration, automatic poll/focus, all four fields, reload, delayed GET/POST, offline merge/retry, user isolation and logout (mock API)');
 }finally{for(const d of devices)await d.context.close();await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
