// Real account API and disk, independent browser storage. No external services or live accounts.
const fs=require('node:fs'),assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {once}=require('node:events');
const {chromium,webkit}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const fixture=`
import sys
sys.path[:0]=['scripts','services/api']
from test_api_machines import MachineRoutingTests
t=MachineRoutingTests()
t.setUp()
try:
    t.use({name:t.machine('217') for name in ('webuser','other','legacy')})
    t.app.Handler.allowed_origin=f"http://127.0.0.1:{t.api.server_port}"
    print(t.api.server_port,flush=True)
    sys.stdin.readline()
finally:
    t.tearDown()
`;
(async()=>{
 const server=spawn(process.env.PYTHON||'python3',['-u','-B','-c',fixture],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;
 server.stderr.on('data',d=>stderr+=d);
 const errors=[],html=fs.readFileSync('apps/mobile/index.html');
 try{
  const port=await new Promise((resolve,reject)=>{
   server.stdout.once('data',d=>resolve(Number(d.toString().trim())));
   server.once('exit',()=>reject(new Error(stderr.slice(-1000))));
  });
  const origin='http://127.0.0.1:'+port;
  browser=process.env.WA_TEST_WEBKIT?await webkit.launch():await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  async function open(width,user,old){
   const page=await browser.newPage({viewport:{width,height:820},isMobile:width<700});
   page.setDefaultTimeout(15000);
   const device={page,user,offline:false,posted:0,unchanged:0};
   page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(({old,user})=>{
    window.EventSource=class extends EventTarget{close(){}};
    if(old&&!sessionStorage.seeded){sessionStorage.seeded='yes';localStorage.setItem('workanywhere-message-avatar:'+user,old)}
   },{old,user});
   await page.route(/^https?:/,async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;
    if(path==='/')return route.fulfill({contentType:'text/html',body:html});
    if(path==='/api/preferences'||path==='/api/preferences/avatar'){
     if(path.endsWith('/avatar')){
      if(device.offline)return route.abort('internetdisconnected');
      if(req.method()==='POST')device.posted++;
      if(req.headers()['x-avatar-revision'])device.unchanged++;
     }
     return route.continue({headers:{...req.headers(),'X-WorkAnywhere-User':device.user}});
    }
    if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',providers:[{id:'codex',ready:true}],projects:[]}});
    return route.fulfill({json:{}});
   });
   await page.goto(origin+'/#settings');
   await ready(device);
   await page.click('#tab-appearance');
   return device;
  }
  async function ready(d){
   await d.page.waitForFunction(user=>avatarSync?.owner===user&&!avatarSync.busy&&!preferenceBusy,d.user);
  }
  async function refresh(d){
   await d.page.evaluate(()=>window.dispatchEvent(new Event('focus')));
   await ready(d);
  }
  const choice=d=>d.page.evaluate(()=>messageAvatar);
  const select=async(d,id)=>{await d.page.click('#avatarPresets [data-choice="'+id+'"]');await ready(d)};
  const desktop=await open(1280,'webuser','tabby'),phone=await open(390,'webuser');
  assert.equal(await choice(phone),'tabby','existing preset initializes an empty account');
  await select(phone,'capybara');await refresh(desktop);
  assert.equal(await choice(desktop),'capybara');
  await desktop.page.locator('#avatarPhoto').setInputFiles('apps/mobile/assets/redpanda.png');
  await desktop.page.waitForFunction(()=>messageAvatar.startsWith('data:image/jpeg')&&!avatarSync.pending&&!avatarSync.busy);
  const thumb=await choice(desktop);
  await refresh(phone);assert.equal(await choice(phone),thumb);
  assert(thumb.length<90000&&phone.unchanged>0);
  await phone.page.evaluate(()=>localStorage.clear());
  await phone.page.reload();await ready(phone);assert.equal(await choice(phone),thumb);
  phone.offline=true;await select(phone,'shiba');
  assert.equal(await choice(phone),'shiba');
  await desktop.page.click('#resetAvatar');await ready(desktop);
  phone.offline=false;await refresh(phone);
  assert.equal(await choice(phone),'coder','offline change may not overwrite a newer reset');
  await refresh(desktop);assert.equal(await choice(desktop),'coder');
  phone.offline=true;await select(phone,'sun');phone.offline=false;
  await phone.page.reload();await ready(phone);await refresh(desktop);
  assert.equal(await choice(desktop),'sun','pending explicit choice survives a reload');
  await desktop.page.evaluate(()=>{saveMessageAvatar('orbit');saveMessageAvatar('mint')});
  await ready(desktop);await refresh(phone);assert.equal(await choice(phone),'mint');
  phone.user='other';await refresh(phone);
  assert.equal(await choice(phone),'coder');
  await select(phone,'panda');await refresh(desktop);assert.equal(await choice(desktop),'mint');
  const legacy=await open(390,'legacy',thumb);
  assert.equal(legacy.posted,0,'old local photo must stay private until explicitly synchronized');
  await legacy.page.click('#syncLocalAvatar');await ready(legacy);
  assert.equal(legacy.posted,1);
  const another=await open(1280,'legacy');assert.equal(await choice(another),thumb);
  assert.deepEqual(errors,[]);
  console.log('PASS real account avatar sync across desktop and phone, photo consent, migration, reset, conflicts, rapid edits, account isolation');
 }catch(error){console.error(stderr.slice(-1100));throw error}
 finally{
  if(browser)await browser.close();
  server.stdin.end();
  if(server.exitCode===null)await once(server,'exit');
 }
})().catch(e=>{console.error(String(e).slice(0,360),e.stack?.split('\n').filter(x=>x.includes('.cjs:')).slice(-3));process.exitCode=1});
