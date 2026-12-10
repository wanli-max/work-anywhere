// Actual shared project source -> draft -> recipient bytes, synthetic users and no models.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const standalone=process.env.SHARED_SOURCE_BACKEND==='standalone';
 const child=spawn('python',['-u',standalone?'scripts/test_gemini_standalone_attachments.py':'scripts/test_shared_source_outputs.py',standalone?'--shared-browser-fixture':'--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',s=>stderr+=s);const values=[],waiting=[];
 readline.createInterface({input:child.stdout}).on('line',s=>{try{const value=JSON.parse(s);if(waiting.length)waiting.shift()(value);else values.push(value)}catch{}});
 const next=()=>values.length?Promise.resolve(values.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr.slice(-2000))),15000);waiting.push(v=>{clearTimeout(timer);resolve(v)})});
 const command=async op=>{const result=next();child.stdin.write(JSON.stringify({op})+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390]){
   await command('online');const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[];page.setDefaultTimeout(10000);page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(provider=>localStorage.setItem('workanywhere-provider',provider),fixture.provider||'claude');
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();await page.fill('#reply','keep unrelated draft');
   const originalImage=page.locator('[data-message-id="guest-output"] img[data-local-image-path]');
   await originalImage.locator('xpath=..').scrollIntoViewIfNeeded();
   await page.waitForFunction(()=>document.querySelector('[data-message-id="guest-output"] img')?.naturalWidth===320).catch(async e=>{console.error(await page.locator('[data-message-id="guest-output"]').evaluate(n=>n.outerHTML));throw e});
   await page.evaluate(fixture=>{
     const pending=bubble('assistant','![图片](图片.png)',document.getElementById('messages'),'guest-output','final_answer',true);
     pending.id='shared-stream-test';setBubbleAttachments(pending,[],fixture.thread,fixture.machine);
     if(pending.querySelector('img').hasAttribute('src'))throw Error('streaming image must await native association');
     updateBubble(pending,'assistant','![图片](图片.png)','final_answer',false);
     setBubbleAttachments(pending,[],fixture.thread,fixture.machine);
   },fixture);
   await page.waitForFunction(()=>document.querySelector('#shared-stream-test img')?.naturalWidth===320);
   await page.evaluate(()=>document.getElementById('shared-stream-test').remove());
   const originalURL=await originalImage.getAttribute('src');
   assert(originalURL.includes('message_id=guest-output')&&originalURL.includes('image_href=')&&!originalURL.includes('path='));
   assert.deepEqual(await (await context.request.get(base+originalURL)).body(),Buffer.from(fixture.png,'base64'));
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/shared-original-image-'+width+'.png',fullPage:true})}
   await page.reload();await page.waitForFunction(()=>document.querySelector('[data-message-id="guest-output"] img')?.naturalWidth===320);await page.fill('#reply','keep unrelated draft');
   const raw=await context.request.get(base+'/api/codex/threads/'+fixture.thread+'/image?machine='+fixture.machine+'&path='+encodeURIComponent('图片.png'));
   assert.equal(raw.status(),403,'shared raw path remains denied');
   await page.locator('[data-message-id="guest-output"] .forward-message').click();await page.click('#forwardSelectionNext');
   await page.waitForFunction(()=>!document.getElementById('forwardSend').disabled);
   assert.equal(await page.locator('#forwardPackage .forward-package-asset').count(),2);
   await page.locator('#forwardPackage img').scrollIntoViewIfNeeded();await page.waitForFunction(()=>document.querySelector('#forwardPackage img')?.naturalWidth===320);
   assert(!(await page.locator('#forwardPackage').innerText()).includes('文件工具'));
   const prepared=await page.evaluate(()=>forwardPrepared);assert.deepEqual(prepared.package.issues,[]);
   for(const asset of prepared.package.assets){const resource=await context.request.get(base+'/api/inbox/drafts/'+prepared.id+'/attachments/'+asset.id);assert.equal(resource.status(),200);assert.deepEqual(await resource.body(),Buffer.from(asset.kind==='image'?fixture.png:fixture.pdf,'base64'))}
   await page.selectOption('#forwardTo','carol');await page.fill('#forwardNote','shared-output-'+width);
   const sourceCDP=await context.newCDPSession(page);await sourceCDP.send('Network.enable');await sourceCDP.send('Network.clearBrowserCache');await sourceCDP.send('Network.setCacheDisabled',{cacheDisabled:true});
   await command('offline');assert.deepEqual(await (await context.request.get(base+originalURL)).body(),Buffer.from(fixture.png,'base64'));await page.click('#forwardSend');await page.waitForFunction(()=>!document.getElementById('forwardDialog').open);
   assert.equal(await page.locator('#reply').inputValue(),'keep unrelated draft');
   const recipient=await browser.newContext({viewport:{width,height:900}});
   await recipient.addCookies([{name:'lab-session',value:fixture.recipient_session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const inbox=await recipient.newPage();inbox.on('pageerror',error=>errors.push(error.message));inbox.setDefaultTimeout(10000);const sourceReads=[];
   inbox.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/api/codex/threads/'))sourceReads.push(r.url())});
   await inbox.goto(base);await inbox.getByRole('link',{name:'查看站内消息'}).click();await inbox.waitForFunction(()=>document.getElementById('inboxDialog')?.open);await inbox.locator('.inbox-item').filter({hasText:'shared-output-'+width}).click();
   await inbox.waitForFunction(()=>document.querySelector('#inboxDetailBody img')?.naturalWidth===320);
   assert(!(await inbox.locator('#inboxDetailBody').innerText()).includes('文件工具'));
   assert(await inbox.locator('#inboxNoMachine').isVisible());assert(await inbox.locator('#inboxTargetControls').isHidden());assert(await inbox.locator('#inboxDispatch').isHidden());
   const image=inbox.locator('#inboxDetailBody img');assert((await image.getAttribute('src')).startsWith('/api/inbox/'));
   const link=inbox.locator('#inboxDetailBody .markdown a').filter({hasText:'报告'});const url=await link.getAttribute('href');assert(url.startsWith('/api/inbox/'));
   const pdf=await recipient.request.get(base+url);assert.deepEqual(await pdf.body(),Buffer.from(fixture.pdf,'base64'));
   await image.scrollIntoViewIfNeeded();if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await inbox.screenshot({path:process.env.TEST_SCREENSHOTS+'/shared-output-inbox-'+width+'.png',fullPage:true})}
   const recipientCDP=await recipient.newCDPSession(inbox);await recipientCDP.send('Network.enable');await recipientCDP.send('Network.clearBrowserCache');await recipientCDP.send('Network.setCacheDisabled',{cacheDisabled:true});
   await inbox.reload();await inbox.waitForFunction(()=>document.getElementById('inboxDialog')?.open);await inbox.locator('.inbox-item').filter({hasText:'shared-output-'+width}).click();await inbox.waitForFunction(()=>document.querySelector('#inboxDetailBody img')?.naturalWidth===320);
   assert.deepEqual(sourceReads,[]);assert.deepEqual(errors,[]);await recipient.close();await context.close();
  }
  console.log('PASS shared guest project assistant PNG/PDF -> private preview -> recipient, original raw path denied, source offline and cleared-cache recipient reload at 1280/390; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
