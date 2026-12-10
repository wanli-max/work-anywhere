// Two isolated browsers use the real API and on-disk PreferenceStore.
// Only the edge login identity and unrelated bridge content are synthetic.
const {spawn}=require('node:child_process');
const readline=require('node:readline'),fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_user_preferences.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;const contexts=[],errors=[],unexpected=[];
 child.stderr.on('data',data=>stderr+=data);
 const waiting=[],received=[];
 readline.createInterface({input:child.stdout}).on('line',line=>{const data=JSON.parse(line);if(waiting.length)waiting.shift()(data);else received.push(data)});
 const next=()=>received.length?Promise.resolve(received.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);waiting.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 const defaults={theme:'gemini-light',sendMode:'fast',runningSend:'queued',fastDelivery:'queue'};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  async function session(context,user){await context.clearCookies();await context.addCookies([{name:'lab-session',value:fixture.sessions[user],domain:'127.0.0.1',path:'/'}])}
  async function device(width,legacy){
   legacy={'workanywhere-machines':JSON.stringify([{id:'217',label:'CLI'},{id:'218',label:'Desktop'}]),...legacy};
   const context=await browser.newContext({viewport:{width,height:900}});contexts.push(context);await session(context,'jontyhuang');
   const page=await context.newPage();page.setDefaultTimeout(7000);
   page.on('pageerror',e=>errors.push(e.message));
   page.on('request',r=>{if(r.method()==='POST'&&!['/api/preferences','/api/push/register'].includes(new URL(r.url()).pathname))unexpected.push(new URL(r.url()).pathname)});
   await page.addInitScript(legacy=>{if(!localStorage.getItem('preference-http-seeded')){for(const [k,v] of Object.entries(legacy))localStorage.setItem(k,v);localStorage.setItem('preference-http-seeded','1')}},legacy);
   await page.goto(base);await saved(page);return {context,page};
  }
  async function saved(page){await page.waitForFunction(()=>!!accountPreferencesUser&&!preferenceBusy&&!Object.keys(pendingPreferences).length)}
  async function pick(page,name,value){if(!await page.locator('#settingsDialog').evaluate(n=>n.open))await page.locator('#settingsButton').click();await page.locator(`input[name="${name}"][value="${value}"]`).check();await saved(page)}
  async function values(page){return page.evaluate(()=>({...accountPreferences}))}
  async function sync(page,expected){await page.waitForFunction(expected=>Object.entries(expected).every(([k,v])=>accountPreferences[k]===v),expected,{timeout:14000})}
  const desktop=await device(1280,{'workanywhere-machine':'218','workanywhere-theme':'classic','workanywhere-send-mode':'confirm','workanywhere-running-send':'steer'});
  assert.deepEqual(await values(desktop.page),{...defaults,theme:'classic',sendMode:'confirm',runningSend:'steer'});
  const phone=await device(390,{'workanywhere-machine':'217','workanywhere-theme':'orange'});
  assert.deepEqual(await values(phone.page),await values(desktop.page),'stored account settings win over second-device legacy state');
  const started=Date.now();await pick(desktop.page,'theme','gemini-dark');await sync(phone.page,{theme:'gemini-dark'});
  const pollMs=Date.now()-started;assert(pollMs<14000,'automatic visible-page polling remains bounded');
  await pick(phone.page,'sendMode','fast');await pick(phone.page,'runningSend','queued');await sync(desktop.page,{sendMode:'fast'});await pick(desktop.page,'fastDelivery','immediate');
  await sync(desktop.page,{sendMode:'fast',runningSend:'queued'});await sync(phone.page,{fastDelivery:'immediate'});
  await Promise.all([pick(desktop.page,'theme','orange'),pick(phone.page,'runningSend','steer')]);
  await sync(desktop.page,{theme:'orange',runningSend:'steer'});await sync(phone.page,{theme:'orange',runningSend:'steer'});
  await desktop.context.setOffline(true);
  await desktop.page.locator('input[name="theme"][value="classic"]').check();
  await desktop.page.waitForFunction(()=>!preferenceBusy&&document.getElementById('preferenceSyncStatus').textContent.includes('失败'));
  await pick(phone.page,'runningSend','queued');
  await desktop.context.setOffline(false);await saved(desktop.page);
  await sync(phone.page,{theme:'classic',runningSend:'queued'});await sync(desktop.page,{theme:'classic',runningSend:'queued'});
  const persisted=await command({op:'reload-store'});
  assert.deepEqual(persisted.jontyhuang.settings,{theme:'classic',sendMode:'fast',runningSend:'queued',fastDelivery:'immediate'});
  await desktop.page.reload();await saved(desktop.page);assert.deepEqual(await values(desktop.page),persisted.jontyhuang.settings);
  await session(phone.context,'bob');await phone.page.reload();await saved(phone.page);assert.deepEqual(await values(phone.page),defaults,'account switch does not inherit Alice');
  await pick(phone.page,'theme','orange');assert.deepEqual((await command({op:'peek'})).jontyhuang.settings,persisted.jontyhuang.settings);
  const invalid=await phone.context.request.post(base+'/api/preferences',{data:{user:'jontyhuang',settings:{theme:'classic'}}});assert.equal(invalid.status(),400);
  await session(phone.context,'jontyhuang');await phone.page.reload();await saved(phone.page);assert.deepEqual(await values(phone.page),persisted.jontyhuang.settings);
  const anonymous=await browser.newContext();contexts.push(anonymous);assert.equal((await anonymous.request.get(base+'/api/preferences')).status(),401);
  fs.mkdirSync('artifacts/preferences-http',{recursive:true});
  for(const [name,d] of [['desktop',desktop],['mobile',phone]]){if(!await d.page.locator('#settingsDialog').evaluate(n=>n.open))await d.page.locator('#settingsButton').click();await d.page.screenshot({path:'artifacts/preferences-http/'+name+'.png'})}
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[],'settings flow sends no model/message/queue requests');
  fs.writeFileSync('artifacts/preferences-http/result.json',JSON.stringify({pollMs,settings:persisted.jontyhuang.settings,realPreferencesHTTP:true,realDiskReload:true,syntheticEdgeIdentity:true,models:0,unexpectedPosts:unexpected},null,2));
  console.log('PASS real API/disk + independent Chrome 1280/390: migration, all fields, automatic polling '+pollMs+'ms, concurrent merge, offline recovery, store reload, user isolation and authentication rejection; synthetic edge identity, no model calls');
 }catch(error){
  for(const context of contexts)for(const page of context.pages())console.error('DIAGNOSTIC',JSON.stringify(await page.evaluate(()=>({classes:document.documentElement.className,settings:accountPreferences,provider:workspaceProvider,runningDisplay:getComputedStyle(document.getElementById('runningSendOptions')).display,sendMode:sendMode(),dialog:document.getElementById('settingsDialog').open}))));
  throw error;
 }finally{
  for(const context of contexts)await context.close();if(browser)await browser.close();
  if(child.exitCode===null){const stopped=new Promise(resolve=>child.once('exit',resolve));child.stdin.end('{"op":"stop"}\n');await stopped}
 }
})().catch(e=>{console.error(e);process.exitCode=1});
