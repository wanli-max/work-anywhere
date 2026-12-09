// Visible inbox -> real isolated API/bridge admission; workers remain stopped.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_forward_dispatch_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const pending=[];readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),25000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  let expected=0;
  for(const width of [1280,390]){
   if(width===390)await command({op:'new'});
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(10000);const errors=[],posts=[];
   page.on('pageerror',error=>errors.push(error.message));
   page.on('request',request=>{if(/\/api\/inbox\/[^/]+\/dispatch$/.test(new URL(request.url()).pathname))posts.push(request.postDataJSON())});
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);
   if(width===1280){await page.locator('.thread').first().click();await page.fill('#reply','keep this composer draft')}
   await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
   await page.waitForFunction(()=>!document.querySelector('#inboxTargetMachine').disabled);
   await page.waitForFunction(()=>document.querySelectorAll('#inboxTargetMachine option').length===2);
   await page.selectOption('#inboxTargetMachine','mirror');
   const target=JSON.stringify({kind:'thread',thread_id:fixture.thread});
   await page.waitForFunction(value=>[...document.querySelector('#inboxTargetThread').options].some(option=>option.value===value),target);
   await page.selectOption('#inboxTargetThread',target);await page.fill('#inboxTargetModel','default');
   let release,seen;const gate=new Promise(resolve=>release=resolve),observed=new Promise(resolve=>seen=resolve);
   await page.route('**/api/inbox/*/dispatch',async route=>{const response=await route.fetch();seen();await gate;await route.abort('failed')});
   if(width===390)await page.route('**/api/inbox/dispatches/*',route=>route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({error:'synthetic receipt unavailable',uncertain:true})}));
   await page.click('#inboxDispatch');await observed;
   assert(await page.locator('#inboxClose').isDisabled());assert(await page.locator('#inboxDelete').isDisabled());
   await page.keyboard.press('Escape');assert(await page.locator('#inboxDialog').evaluate(element=>element.open));
   assert(await page.locator('#inboxDispatch').isDisabled());
   release();
   if(width===390){
    await page.locator('#inboxDeliveryStatus').filter({hasText:'尚未确认交付'}).waitFor();
    assert(await page.locator('#inboxTargetMachine').isDisabled());assert(await page.locator('#inboxTargetModel').isDisabled());
    assert(await page.locator('#inboxDeliveryAgain').isHidden());
    await page.unroute('**/api/inbox/dispatches/*');await page.click('#inboxDeliveryCheck');
   }
   await page.locator('#inboxDeliveryStatus').filter({hasText:'目标已接收完整消息包'}).waitFor();
   if(width===1280)assert.equal(await page.locator('#reply').inputValue(),'keep this composer draft');
   assert.equal(posts.length,1);assert.equal(posts[0].target_machine_id,'mirror');assert.deepEqual(posts[0].target,JSON.parse(target));
   assert.equal(posts[0].model,'default');assert.equal(Object.hasOwn(posts[0],'text'),false);assert.equal(Object.hasOwn(posts[0],'files'),false);
   const stats=await command({op:'stats'});assert.equal(stats.new_jobs,++expected);assert(stats.attachments.every(count=>count===3));
   await page.unroute('**/api/inbox/*/dispatch');await page.reload();await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
   await page.locator('#inboxDeliveryStatus').filter({hasText:'目标已接收完整消息包'}).waitFor();
   assert.equal(await page.locator('#inboxTargetMachine').inputValue(),'mirror');assert.equal(await page.locator('#inboxTargetModel').inputValue(),'default');
   assert.equal(await page.locator('#inboxTargetThread').inputValue(),target);assert(await page.locator('#inboxDispatch').isDisabled());
   assert.equal(posts.length,1,'refresh does not resubmit');
   await page.locator('#inboxDeliveryStatus').scrollIntoViewIfNeeded();
   assert(await page.locator('#inboxDeliveryOpen').isVisible());assert(await page.locator('#inboxDeliveryOpen').getAttribute('href').then(href=>href.includes('machine=mirror')));
   fs.mkdirSync('artifacts',{recursive:true});await page.screenshot({path:'artifacts/inbox-dispatch-'+width+'.png',animations:'disabled'});
   const box=await page.locator('#inboxTargetMachine').boundingBox();assert(box.x>=0&&box.x+box.width<=width);
   assert.deepEqual(errors,[]);await context.close();
  }
  process.stdout.write('Inbox full-package dispatch/recovery passed at 1280/390; no model workers.\n');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>{child.once('exit',resolve);setTimeout(()=>{child.kill();resolve()},5000).unref()})}
})().catch(error=>{console.error(error);process.exitCode=1});
