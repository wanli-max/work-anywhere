// Actual HTTP/relay/files, synthetic assistant transcript; never calls a model.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const {createHash}=require('node:crypto');
(async()=>{
 const child=spawn('python',['-u','scripts/test_local_image_http.py','--long-browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',s=>stderr+=s);const queued=[],waiting=[];
 readline.createInterface({input:child.stdout}).on('line',s=>{try{const v=JSON.parse(s);if(waiting.length)waiting.shift()(v);else queued.push(v)}catch{}});
 const next=()=>queued.length?Promise.resolve(queued.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr.slice(-2000))),15000);waiting.push(v=>{clearTimeout(timer);resolve(v)})});
 const command=async op=>{const result=next();child.stdin.write(JSON.stringify({op})+'\n');return result};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[],paths=[];page.setDefaultTimeout(9000);
   page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>paths.push(r.url()));
   await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','claude'));
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   let image=page.locator('img[data-local-image-path="测试 image.png"]').last();
   await image.waitFor({state:'attached'});try{await image.scrollIntoViewIfNeeded()}catch(error){console.error('image-state',await image.locator('xpath=following-sibling::span[1]').innerText());console.error(stderr.slice(-1800));throw error}
   await page.waitForFunction(()=>{const img=[...document.querySelectorAll('img[data-local-image-path="测试 image.png"]')].at(-1);return img?.naturalWidth===320&&img.naturalHeight===180});
   assert((await image.getAttribute('src')).includes('/threads/'+fixture.thread+'/image?'));
   const bounds=await image.boundingBox();assert(bounds.width<=width&&Math.abs(bounds.width/bounds.height-320/180)<.02);
   assert.equal(await page.locator('img[data-local-image-path="code.png"]').count(),0);
   assert(!paths.some(u=>/file:|ordinary|code\.png/.test(u)));
   let pages=0;
   while(await page.locator('#older').isVisible()){
    const before=await page.locator('#messages .bubble').count();await page.locator('#older').click();
    await page.waitForFunction(count=>document.querySelectorAll('#messages .bubble').length>count&&!historyBusy,before);
    assert(++pages<30,'pagination must terminate for the fixed synthetic history');
   }
   assert(paths.filter(url=>url.includes('cursor=')).length>=2,'exercise multiple real cursor requests');
   assert.equal(await page.locator('#messages img[data-local-image-path]').count(),fixture.history_pairs);
   const text=await page.locator('#messages').innerText();
   for(let index=0;index<fixture.history_pairs;index++){assert(text.includes('History user '+index+'\n'));assert(text.includes('History image '+index+'\n'))}
   assert.equal(await page.locator('#messages .bubble[data-message-id]').evaluateAll(nodes=>new Set(nodes.map(node=>node.dataset.messageId)).size),await page.locator('#messages .bubble[data-message-id]').count(),'no duplicate identities after pagination');
   const previousIds=await page.locator('#messages .bubble[data-message-id]').evaluateAll(nodes=>nodes.map(node=>node.dataset.messageId));
   if(width===390)await page.click('#back');
   await page.locator('.thread').filter({hasText:'Other recovery thread'}).first().click();
   await page.waitForFunction(tid=>selectedThread?.id===tid&&!historyBusy,fixture.other_thread);
   assert.equal(await page.locator('#messages img').count(),0,'other session contains no previous images');
   assert(await page.evaluate(ids=>[...document.querySelectorAll('#messages .bubble[data-message-id]')].every(node=>!ids.includes(node.dataset.messageId)),previousIds),'old message nodes must leave the current history');
   if(width===390)await page.click('#back');
   const reenteredImage=page.waitForResponse(response=>response.status()===200&&response.url().includes('/threads/'+fixture.thread+'/image?'));
   await page.locator('.thread').filter({hasText:'hello'}).first().click();
   await page.waitForFunction(tid=>selectedThread?.id===tid&&!historyBusy,fixture.thread);
   await page.locator('img[data-local-image-path="测试 image.png"]').last().scrollIntoViewIfNeeded();
   assert.equal(createHash('sha256').update(await (await reenteredImage).body()).digest('hex'),fixture.image_sha256);
   await page.waitForFunction(()=>[...document.querySelectorAll('img[data-local-image-path="测试 image.png"]')].at(-1)?.naturalWidth===320);
   image=page.locator('img[data-local-image-path="测试 image.png"]').first();const first=image;await first.scrollIntoViewIfNeeded();await page.waitForFunction(()=>document.querySelector('img[data-local-image-path="测试 image.png"]')?.naturalWidth===320);
   const cdp=await context.newCDPSession(page);await cdp.send('Network.enable');await cdp.send('Network.clearBrowserCache');await cdp.send('Network.setCacheDisabled',{cacheDisabled:true});
   await page.fill('#reply','unsent offline recovery draft');await command('offline');
   await image.evaluate(img=>{img.src=img.src+'&offline-recovery=1'});
   const imageState=image.locator('xpath=following-sibling::span[1]');
   await imageState.locator('button').waitFor({state:'visible'});
   await page.waitForFunction(()=>document.querySelector('img[data-local-image-path="测试 image.png"]')?._imageState?.textContent.match(/离线|未连接|无法连接|连接失败/));
   await command('online');
   const restored=page.waitForResponse(r=>r.status()===200&&r.url().includes('/image?')&&decodeURIComponent(r.url()).includes('测试 image.png'));
   await imageState.locator('button').click();
   assert.equal(createHash('sha256').update(await (await restored).body()).digest('hex'),fixture.image_sha256);
   await page.waitForFunction(()=>document.querySelector('img[data-local-image-path="测试 image.png"]')?.naturalWidth===320);
   assert.equal(await page.locator('#reply').inputValue(),'unsent offline recovery draft');
   const refreshed=page.waitForResponse(response=>new URL(response.url()).pathname==='/api/codex/threads/'+fixture.thread&&response.status()===200);
   const refreshedImage=page.waitForResponse(response=>response.status()===200&&response.url().includes('/image?')&&decodeURIComponent(response.url()).includes('测试 image.png'));
   await page.reload();await refreshed;
   await page.waitForFunction(()=>selectedThread&&!historyBusy&&(cachedThreadEntry(selectedThread.id)?.messages.length||0)>0);
   // A cold refresh may legitimately restore a smaller first page. Validate all
   // authoritative records through the cursor, rather than a cache-size policy.
   let refreshedPages=0;
   while(await page.locator('#older').isVisible()){
    const count=await page.locator('#messages .bubble').count();await page.locator('#older').click();
    try{await page.waitForFunction(count=>document.querySelectorAll('#messages .bubble').length>count&&!historyBusy,count)}catch(error){console.error('cold-cursor-diagnostic',{width,before:count,recent:paths.filter(url=>/threads\//.test(url)).slice(-8),state:await page.evaluate(()=>({user:accountPreferencesUser,projectBusy,historyBusy,historyVersion,cursor:historyCursor,thread:selectedThread?.id,rows:[...document.querySelectorAll('#messages .bubble')].map(node=>node.dataset.messageId),cache:[...threadCache].map(([id,row])=>({id,count:row.messages.length,next:row.nextCursor,owner:row.cacheUser}))}))});throw error}
    assert(++refreshedPages<30,'cold refresh pagination terminates');
   }
   const refreshedIds=await page.locator('#messages .bubble[data-message-id]').evaluateAll(nodes=>nodes.map(node=>node.dataset.messageId));
   assert.deepEqual(refreshedIds,previousIds,'cold refresh recovers every original record in order');
   assert.equal(await page.locator('#messages img[data-local-image-path]').count(),fixture.history_pairs,'all original images remain recoverable after cold refresh');
   await page.locator('img[data-local-image-path="测试 image.png"]').last().scrollIntoViewIfNeeded();
   assert.equal(createHash('sha256').update(await (await refreshedImage).body()).digest('hex'),fixture.image_sha256);
   await page.waitForFunction(()=>[...document.querySelectorAll('img[data-local-image-path="测试 image.png"]')].at(-1)?.naturalWidth===320);
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/local-images-'+width+'.png',fullPage:true})}
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS 1280/390 actual native cursor pagination, 160 messages/80 images, visible session round trip, cleared-cache offline/reconnect SHA256 and reload; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
