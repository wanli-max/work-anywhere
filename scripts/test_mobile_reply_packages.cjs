// Actual watcher -> source/relay export -> controlled copies -> visible recipient inbox.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_forward_reply.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);
 const pending=[];readline.createInterface({input:child.stdout}).on('line',line=>pending.shift()?.(JSON.parse(line)));
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),25000);pending.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=async body=>{const result=next();child.stdin.write(JSON.stringify(body)+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900},acceptDownloads:true});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();page.setDefaultTimeout(10000);const errors=[],localRequests=[];
   page.on('pageerror',error=>errors.push(error.message));
   page.on('request',request=>{if(/\/api\/codex\/.*(?:file|resource)|file:\/\//.test(request.url()))localRequests.push(request.url())});
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
   assert.match(await page.locator('#inboxDetailNote').innerText(),/第 3 轮/);
   assert.equal(await page.locator('#inboxDetailBody .forward-package-message').count(),1);
   assert.equal(await page.locator('#inboxDetailBody .forward-package-asset').count(),3);
   await page.locator('#inboxDetailBody img').scrollIntoViewIfNeeded();
   await page.waitForFunction(()=>[...document.querySelectorAll('#inboxDetailBody img')].every(image=>image.complete&&image.naturalWidth===320));
   const pdf=page.locator('#inboxDetailBody a').filter({hasText:'下载 报告 空格 (v2).pdf'});
   const [download]=await Promise.all([page.waitForEvent('download'),pdf.click()]);
   assert.equal(download.suggestedFilename(),'报告 空格 (v2).pdf');
   assert.deepEqual(fs.readFileSync(await download.path()),Buffer.from('%PDF exact automatic reply'));
   assert.deepEqual(localRequests,[],'recipient never requests sender local paths');
   const response=await context.request.get(base+'/api/inbox');
   const received=(await response.json()).messages.find(message=>message.id===fixture.id);
   assert.equal(received.forward_package.messages[0].text,fixture.text,'original whitespace is preserved');
   assert.equal(received.auto_reply,true);assert.equal(received.collab_round,3);
   await page.locator('#inboxDetailBody').evaluate(element=>element.scrollTop=0);
   fs.mkdirSync('artifacts',{recursive:true});await page.screenshot({path:'artifacts/automatic-reply-inbox-'+width+'.png',animations:'disabled'});
   assert.equal((await command({op:'poll'})).count,1,'watcher replay does not duplicate the inbox');
   await page.reload();await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
   assert.equal(await page.locator('#inboxDetailBody .forward-package-asset').count(),3,'copies survive source offline and refresh');
   assert.deepEqual(errors,[]);await context.close();
  }
  const context=await browser.newContext();await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
  const page=await context.newPage();await page.goto(base);await page.click('#inboxButton');await page.locator('.inbox-item').first().click();
  page.once('dialog',dialog=>dialog.accept());await page.click('#inboxDelete');
  assert.equal((await command({op:'poll'})).count,0,'deleted received reply is not resurrected');await context.close();
  process.stdout.write('Watcher reply package copies/download/refresh/offline/delete passed at 1280/390; no model calls.\n');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>{child.once('exit',resolve);setTimeout(()=>{child.kill();resolve()},5000).unref()})}
})().catch(error=>{console.error(error);process.exitCode=1});
