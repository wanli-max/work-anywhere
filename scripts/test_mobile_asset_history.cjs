// Actual API/relay/bridge/storage. Synthetic transcript completion, no model calls.
const {spawn}=require('child_process'),readline=require('readline'),fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const desktop=process.env.ASSET_BACKEND==='desktop';
 const codex=process.env.ASSET_BACKEND==='codex';
 const child=spawn(process.env.PYTHON||'python',['-u',desktop?'scripts/test_desktop_structured_attachments.py':'scripts/test_attachment_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',chunk=>stderr+=chunk);const lines=[],waiters=[];
 readline.createInterface({input:child.stdout}).on('line',line=>{try{const value=JSON.parse(line);if(waiters.length)waiters.shift()(value);else lines.push(value)}catch{}});
 const next=()=>lines.length?Promise.resolve(lines.shift()):new Promise((resolve,reject)=>{
  const timer=setTimeout(()=>reject(new Error('fixture timeout: '+stderr.slice(-2500))),15000);waiters.push(value=>{clearTimeout(timer);resolve(value)});
 });
 let browser;
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true,sameSite:'Lax'}]);
   const page=await context.newPage();page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{
    localStorage.setItem('workanywhere-provider',location.search.includes('codex')?'codex':'claude');localStorage.setItem('workanywhere-send-mode','direct');
    window.assetEvents=[];const NativeEventSource=window.EventSource;
    window.EventSource=class extends NativeEventSource{constructor(...args){super(...args);this.addEventListener('stream',event=>{try{window.assetEvents.push(JSON.parse(event.data))}catch{}})}};
   });
   await page.goto(base+((desktop||codex)?'?codex=1':''));await page.waitForSelector('.thread');
   await page.locator('.thread').filter({hasText:'hello'}).first().click();
   const first=page.locator('[data-attachment-id="'+fixture.asset+'"] img').first();
   await first.scrollIntoViewIfNeeded();await first.waitFor();await page.waitForFunction(id=>{const img=document.querySelector('[data-attachment-id="'+id+'"] img');return img?.complete&&img.naturalWidth>0},fixture.asset);
   assert((await first.getAttribute('src')).startsWith('/api/codex/threads/'+fixture.thread+'/attachments/'));
   assert.equal(await page.locator('[data-attachment-id="'+fixture.asset+'"]').first().locator('..').locator('.message-body').count(),0); // image is outside text body
   assert((await page.locator('#messages').innerText()).includes('exact original'));
   assert(!(await page.locator('#messages').innerText()).includes('用户上传的图片'));
   await page.reload();await page.waitForFunction(id=>[...document.querySelectorAll('[data-attachment-id="'+id+'"] img')].some(img=>img.complete&&img.naturalWidth>0),fixture.asset);
   await page.locator('#attachmentAdd').click();const [photoPicker]=await Promise.all([page.waitForEvent('filechooser'),page.locator('#attachmentPhoto').click()]);
   await photoPicker.setFiles({name:'selected synthetic.png',mimeType:'image/png',buffer:Buffer.from(fixture.png,'base64')});
   await page.waitForFunction(()=>composerImages()[0]?.data);
   assert.equal(await page.locator('.attachment-delivery-hint').count(),0,'selected photo has no technical delivery hint');
   assert(!await page.locator('#imageAttachments').innerText().then(text=>text.includes('文件工具')));
   await page.locator('[aria-label="删除图片"]').click();
   const png=fixture.png;
   await page.evaluate(png=>{
    const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'pasted.png',{type:'image/png'}));
    document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
   },png);
   await page.waitForFunction(()=>composerImages().length===1&&composerImages()[0].data);
   assert.equal(await page.locator('.attachment-delivery-hint').count(),0,'draft has no internal delivery explanation');
   const draft=await page.evaluate(()=>({id:composerImages()[0].id,data:composerImages()[0].data}));assert.match(draft.id,/^[0-9a-f]{32}$/);
   const responsePromise=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/turns'));
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
   const response=await responsePromise;assert.equal(response.status(),202);const submitted=response.request().postDataJSON(),accepted=await response.json();
   assert.equal(submitted.text,'');assert.equal(submitted.images[0].id,draft.id);assert.equal(accepted.attachments[0].id,draft.id);
   child.stdin.write(JSON.stringify({op:'settle'})+'\n');assert((await next()).settled>=1);
   if(!desktop)await page.waitForFunction(id=>window.assetEvents.some(event=>event.role==='user'&&event.text===''&&event.attachments?.some(a=>a.id===id)),draft.id);
   await page.waitForFunction(id=>{const img=document.querySelector('[data-attachment-id="'+id+'"] img');return img?.complete&&img.naturalWidth>0},draft.id);
   await page.reload();
   await page.waitForFunction(id=>{const img=document.querySelector('[data-attachment-id="'+id+'"] img');return img?.complete&&img.naturalWidth>0},draft.id);
   await page.waitForFunction(id=>document.querySelectorAll('[data-attachment-id="'+id+'"]').length===1,draft.id);
   const order=await page.locator('#messages [data-attachment-id]').evaluateAll(nodes=>nodes.map(node=>node.dataset.attachmentId));
   assert(order.indexOf(fixture.asset)<order.indexOf(draft.id),'history keeps original message order');
   const resource=await context.request.get(base+'/api/codex/threads/'+fixture.thread+'/attachments/'+draft.id+'?machine=host');
   assert.equal(resource.status(),200);assert.deepEqual(await resource.body(),Buffer.from(png,'base64'));
   const failedURL='**/api/codex/threads/'+fixture.thread+'/attachments/'+draft.id+'*';
   await page.route(failedURL,route=>route.fulfill({status:503,json:{error:'synthetic resource outage'}}));
   await page.reload();
   const retry=page.locator('[data-attachment-id="'+draft.id+'"] button');await retry.waitFor({state:'visible'});
   assert((await page.locator('[data-attachment-id="'+draft.id+'"]').innerText()).includes('图片暂不可用'));
   await page.unroute(failedURL);await retry.click();
   await page.waitForFunction(id=>{const img=document.querySelector('[data-attachment-id="'+id+'"] img');return img?.complete&&img.naturalWidth>0},draft.id);
   const card=page.locator('[data-attachment-id="'+draft.id+'"]');await card.scrollIntoViewIfNeeded();
   const bounds=await card.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1,'attachment fits viewport');
   assert.equal(await card.locator('.message-asset-method').count(),0,'history has no internal delivery explanation');assert(!(await card.innerText()).includes('文件工具'));
   if(desktop)assert.equal((await page.evaluate(id=>messageAssets([{id,kind:'image',delivery:'file_tool'}])[0],draft.id)).delivery,'file_tool','internal delivery metadata remains available');
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/asset-history-'+(desktop?'desktop-':codex?'codex-':'')+width+'.png',fullPage:true})}
   await page.click('#attachmentAdd');await page.click('#attachmentFile');
   const fileBytes=Buffer.from('<html>synthetic downloadable file '+width+'</html>');
   await page.locator('#attachmentFileInput').setInputFiles({name:'synthetic.html',mimeType:'text/html',buffer:fileBytes});
   await page.waitForFunction(()=>composerFiles().length===1&&composerFiles()[0].data);
   const fileReply=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/turns'));
   await page.click('#send');if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
   const uploaded=await (await fileReply).json();assert(uploaded.attachments?.length===1);
   child.stdin.write(JSON.stringify({op:'settle'})+'\n');await next();
   const link=page.locator('[data-attachment-id="'+uploaded.attachments[0].id+'"] a');await link.waitFor();
   const downloadPromise=page.waitForEvent('download');await link.click();const download=await downloadPromise;
   assert.equal(download.suggestedFilename(),'synthetic.html');
   assert.equal(await download.failure(),null,'download failed: '+stderr.slice(-1800));
   assert.deepEqual(fs.readFileSync(await download.path()),fileBytes);
   assert(!await page.locator('#messages .message-body').filter({hasText:'用户上传的文件'}).count());
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS actual HTTP asset history, pure-image paste, stable identity, refresh and bytes at 1280/390; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(error=>{console.error(error);process.exitCode=1});
