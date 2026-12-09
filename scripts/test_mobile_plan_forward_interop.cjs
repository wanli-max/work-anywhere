// Actual isolated API/SQLite/bridge coexistence check; no plan execution or model calls.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_gemini_standalone_attachments.py','--target-browser-fixture'],{env:{...process.env,TARGET_BACKEND:'gemini-desktop'},stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);const pending=[];
 readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),25000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  fs.mkdirSync('artifacts/main-v30-interop',{recursive:true});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(10000);const errors=[];
   page.on('pageerror',error=>errors.push(error.message));
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.click('#planButton');
   const title='synthetic integration '+width;
   await page.fill('#planInput',title+' first\n'+title+' second');await page.click('#planAddBtn');
   await page.getByText(title+' first',{exact:true}).waitFor();await page.getByText(title+' second',{exact:true}).waitFor();
   await page.screenshot({path:'artifacts/main-v30-interop/plan-'+width+'.png',animations:'disabled'});
   await page.click('#planClose');
   const response=await context.request.get(base+'/api/inbox/users');assert.equal(response.status(),200);
   const directory=await response.json();assert.equal(directory.forward_capabilities.packages,true);assert(Array.isArray(directory.recipient_history));
   assert(directory.users.every(user=>Object.hasOwn(user,'role')));
   await page.click('#inboxButton');await page.locator('#superAgentAskBtn').waitFor();
   await page.locator('#superAgentTeam summary').click();
   await page.locator('.inbox-item').first().click();
   await page.waitForFunction(()=>!document.querySelector('#inboxTargetMachine').disabled);
   assert(await page.locator('#inboxDetailBody').innerText());assert(await page.locator('#inboxTargetModel').isVisible());
   await page.screenshot({path:'artifacts/main-v30-interop/inbox-'+width+'.png',animations:'disabled'});
   await page.click('#inboxClose');await page.locator('.thread').first().click();await page.fill('#reply','unsent integration draft');
   assert(await page.locator('#send').isVisible(),'main mobile send retained');
   if(width===390)await page.click('#back');
   await page.click('#planButton');await page.getByText(title+' first',{exact:true}).waitFor();
   await page.click('#planClose');await page.reload();await page.click('#planButton');
   await page.getByText(title+' second',{exact:true}).waitFor();
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('Plan persistence, team controls, full-package inbox and composer coexist at 1280/390; no execution.');
 }finally{
  if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();
  await new Promise(resolve=>{child.once('exit',resolve);setTimeout(()=>{child.kill();resolve()},5000).unref()});
 }
})().catch(error=>{console.error(error);process.exitCode=1});
