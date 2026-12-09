// Device identity survives automatic history, partial catalog responses, rename and real network loss.
const {spawn}=require('child_process'),readline=require('readline'),fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_desktop_structured_attachments.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',data=>stderr+=data);let ready;
 const start=new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr.slice(-1600))),15000);readline.createInterface({input:child.stdout}).on('line',line=>{if(ready)return;try{ready=JSON.parse(line);clearTimeout(timer);resolve(ready)}catch{}})});
 let browser;
 try{
  const fixture=await start,base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true,sameSite:'Lax'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];let histories=0;
   page.on('pageerror',e=>errors.push(e.message));page.on('response',r=>{if(r.url().includes('/threads/'+fixture.thread+'?')&&r.status()===200)histories++});
   await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','codex'));
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   const initialName=width===1280?'host':'Renamed-'+1280;
   await page.waitForFunction(()=>Boolean(selectedThread));
   await page.waitForTimeout(400);
   const before=await page.locator('#threadProject').innerText();
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/device-open-'+width+'.png',fullPage:true})}
   assert(before.includes(initialName),'device missing after opening/automatic history: '+before);
   await page.evaluate(()=>{window.deviceSamples=[];window.deviceObserver=new MutationObserver(()=>window.deviceSamples.push(document.getElementById('threadProject').textContent));window.deviceObserver.observe(document.getElementById('threadProject'),{childList:true,subtree:true,characterData:true})});
   const reads=histories;await page.waitForTimeout(11500);assert(histories>=reads+2,'two real background history cycles ran');
   const observed=await page.evaluate(()=>[document.getElementById('threadProject').textContent,...window.deviceSamples]);
   assert(observed.every(text=>text.includes(initialName)),'identity flickered across update cycles: '+JSON.stringify(observed));
   const name='Renamed-'+width;
   const rename=await context.request.post(base+'/api/codex/machine-name?machine=host',{headers:{Origin:base},data:{label:name}});assert.equal(rename.status(),200);
   if(await page.locator('#back').isVisible())await page.click('#back');
   await page.click('#refresh');await page.locator('.thread').filter({hasText:'hello'}).first().click();
   await page.waitForFunction(name=>document.getElementById('threadProject').textContent.includes(name),name);
   await page.route('**/api/codex/projects*',async route=>{const response=await route.fetch();const data=await response.json();data.machines=data.machines.map(({label,...m})=>m);await route.fulfill({response,json:data})});
   if(await page.locator('#back').isVisible())await page.click('#back');
   await page.click('#refresh');await page.locator('.thread').filter({hasText:'hello'}).first().click();
   assert((await page.locator('#threadProject').innerText()).includes(name),'missing label response retains known identity');
   await page.unrouteAll({behavior:'wait'});
   await context.setOffline(true);await page.waitForTimeout(6000);
   assert((await page.locator('#threadProject').innerText()).includes(name),'offline status retains identity');
   await context.setOffline(false);await page.waitForFunction(name=>document.getElementById('threadProject').textContent.includes(name),name);
   await page.reload();await page.waitForFunction(name=>document.getElementById('threadProject').textContent.includes(name),name);
   await page.waitForFunction(name=>document.getElementById('threadProject').textContent.includes(name)&&document.getElementById('threadProject').textContent.includes('自动同步中'),name);
   await page.waitForFunction(id=>{const img=document.querySelector('[data-attachment-id="'+id+'"] img');return img?.complete&&img.naturalWidth>0},fixture.asset);
   if(process.env.TEST_SCREENSHOTS)await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/device-restored-'+width+'.png',fullPage:true});
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS real HTTP device subtitle across open, background cycles, rename, partial labels, offline/reconnect and refresh at 1280/390');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(error=>{console.error(error);process.exitCode=1});
