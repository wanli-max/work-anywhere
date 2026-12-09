// Visible latest reply -> real source export/copies, lost-response GET recovery.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_forward_manual_reply.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const pending=[];readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),25000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  let expected=0;
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900},acceptDownloads:true});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(10000);const errors=[],posts=[];
   page.on('pageerror',error=>errors.push(error.message));
   page.on('request',request=>{if(request.method()==='POST'&&new URL(request.url()).pathname==='/api/super-agent/reply/'+fixture.id)posts.push(request.postDataJSON())});
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   const open=async()=>{await page.click('#inboxButton');await page.locator('.inbox-item').filter({hasText:'Please reply with files'}).click();await page.locator('[data-action="forward-latest-reply"]:enabled').waitFor()};
   await page.goto(base);
   if(width===1280){await page.locator('.thread').first().click();await page.fill('#reply','preserve original composer draft')}
   await open();
   const button=page.locator('[data-action="forward-latest-reply"]');
   if(width===390){
    page.once('dialog',dialog=>dialog.dismiss());await button.click();
    assert.equal(posts.length,0,'cancel explicit repeat sends nothing');
    page.once('dialog',dialog=>dialog.accept());
   }
   let release,seen,failGet=false;const gate=new Promise(resolve=>release=resolve),observed=new Promise(resolve=>seen=resolve);
   await page.route('**/api/super-agent/reply/'+fixture.id,async route=>{
    if(route.request().method()!=='POST')return failGet?route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({error:'synthetic receipt unavailable'})}):route.continue();
    await route.fetch();seen();await gate;await route.abort('failed');
   });
   await button.click();await observed;
   assert(await page.locator('#inboxClose').isDisabled());assert(await page.locator('#inboxDelete').isDisabled());
   assert(await page.locator('#inboxTargetThread').isDisabled());assert(await button.isDisabled());
   await page.keyboard.press('Escape');assert(await page.locator('#inboxDialog').evaluate(element=>element.open));
   if(width===390)failGet=true;
   release();
   if(width===390){
    await page.getByRole('button',{name:'重试同一回复给 bob',exact:true}).waitFor();
    assert.equal((await command({op:'count'})).count,expected+1);
    await page.unroute('**/api/super-agent/reply/'+fixture.id);
    await page.getByRole('button',{name:'重试同一回复给 bob',exact:true}).click();
   }
   await page.getByRole('button',{name:'再次转发最新回复给 bob',exact:true}).waitFor();
   expected++;assert.equal((await command({op:'count'})).count,expected);
   assert.equal(posts.length,width===390?2:1);assert.match(posts[0].request_id,/^[0-9a-f]{32}$/);
   if(width===390)assert.deepEqual(posts[0],posts[1],'uncertain retry keeps the same source operation/recipient/predecessor');
   assert.equal(Boolean(posts[0].repeat_of),width===390);
   if(width===1280)assert.equal(await page.inputValue('#reply'),'preserve original composer draft');
   fs.mkdirSync('artifacts',{recursive:true});await page.screenshot({path:'artifacts/manual-reply-'+width+'.png',animations:'disabled'});
   await page.reload();await open();
   await page.getByRole('button',{name:'再次转发最新回复给 bob',exact:true}).waitFor();
   assert.equal(posts.length,width===390?2:1,'refresh only observes the server receipt');
   assert.equal((await command({op:'count'})).count,expected);
   assert.deepEqual(errors,[]);await context.close();
  }
  const recipient=await browser.newContext({viewport:{width:390,height:900},acceptDownloads:true});
  await recipient.addCookies([{name:'lab-session',value:fixture.recipient_session,domain:'127.0.0.1',path:'/'}]);
  const page=await recipient.newPage();await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.goto(base);await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
  assert.equal(await page.locator('#inboxDetailBody .forward-package-asset').count(),3);
  await page.waitForFunction(()=>[...document.querySelectorAll('#inboxDetailBody img')].every(image=>image.complete&&image.naturalWidth===320));
  const [download]=await Promise.all([page.waitForEvent('download'),page.locator('#inboxDetailBody a').filter({hasText:'下载 报告 空格 (v2).pdf'}).click()]);
  assert.deepEqual(fs.readFileSync(await download.path()),Buffer.from('%PDF exact automatic reply'));
  await page.locator('#inboxDetailBody').evaluate(element=>element.scrollTop=0);
  await page.screenshot({path:'artifacts/manual-reply-recipient-390.png',animations:'disabled'});await recipient.close();
  await command({op:'new_task'});
  const replacement=await browser.newContext({viewport:{width:390,height:900}});
  await replacement.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
  const renewed=await replacement.newPage();await renewed.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await renewed.goto(base);await renewed.click('#inboxButton');
  const restored=renewed.waitForResponse(response=>response.request().method()==='GET'&&response.url().includes('/api/super-agent/reply/'+fixture.id));
  await renewed.locator('.inbox-item').filter({hasText:'Please reply with files'}).click();await restored;
  await renewed.getByRole('button',{name:'取消自动转发',exact:true}).waitFor();
  assert.equal(await renewed.locator('[data-action="forward-latest-reply"]').count(),0,'old accepted receipt must not hide a replacement task watch');
  assert.equal((await command({op:'count'})).count,expected);await replacement.close();
  process.stdout.write('Visible manual complete reply, lost-response recovery, repeat confirmation, refresh and recipient bytes passed at 1280/390; no models.\n');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>{child.once('exit',resolve);setTimeout(()=>{child.kill();resolve()},5000).unref()})}
})().catch(error=>{console.error(error);process.exitCode=1});
