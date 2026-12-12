// Actual HTTP/relay/files, synthetic assistant transcript; never calls a model.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const {createHash}=require('node:crypto');
(async()=>{
 const child=spawn('python',['-u','scripts/test_local_image_http.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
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
   const image=page.locator('img[data-local-image-path="测试 image.png"]');
   await image.waitFor();await image.scrollIntoViewIfNeeded();
   await page.waitForFunction(()=>{const img=document.querySelector('img[data-local-image-path="测试 image.png"]');return img?.naturalWidth===320&&img.naturalHeight===180});
   assert((await image.getAttribute('src')).includes('/threads/'+fixture.thread+'/image?'));
   const bounds=await image.boundingBox();assert(bounds.width<=width&&Math.abs(bounds.width/bounds.height-320/180)<.02);
   assert.equal(await page.locator('img[data-local-image-path="code.png"]').count(),0);
   assert(!paths.some(u=>/file:|ordinary|code\.png/.test(u)));
   const fileLink=page.getByRole('link',{name:'查看原图'});
   assert(!paths.some(u=>decodeURIComponent(u).includes('原图 01.PNG')));
   await fileLink.click();
   await page.waitForFunction(()=>document.getElementById('filePreviewBody').textContent!=='正在读取文件…');
   const preview=page.locator('#filePreviewBody img');
   assert.equal(await preview.count(),1,await page.locator('#filePreviewBody').innerText());
   await page.waitForFunction(()=>document.querySelector('#filePreviewBody img')?.naturalWidth===320);
   const source=new URL(await preview.getAttribute('src'),base);
   assert.equal(source.pathname,'/api/codex/threads/'+fixture.thread+'/image');
   assert.equal(source.searchParams.get('machine'),new URL(await image.getAttribute('src'),base).searchParams.get('machine'));
   assert.equal(source.searchParams.get('path'),'原图 01.PNG');
   assert((await preview.boundingBox()).width<=width);
   assert(!paths.some(u=>u.includes('/file?')&&decodeURIComponent(u).includes('原图 01.PNG')));
   await page.click('#filePreviewClose');
   await page.getByRole('link',{name:'已移走的图'}).click();
   await page.waitForFunction(()=>document.getElementById('filePreviewBody').textContent.includes('不存在'));
   await page.click('#filePreviewClose');
   if(width===1280){
    const missing=page.locator('img[data-local-image-path="missing.png"]');
    const state=missing.locator('xpath=following-sibling::span[1]');await state.scrollIntoViewIfNeeded();
    await page.waitForFunction(()=>Array.from(document.querySelectorAll('.message-asset-state')).some(n=>n.textContent.includes('不存在')));
    child.stdin.write(JSON.stringify({op:'repair'})+'\n');await next();await state.locator('button').click();
    await page.waitForFunction(()=>document.querySelector('img[data-local-image-path="missing.png"]')?.naturalWidth===320);
   }
   // Keep an old error diagnosis in flight while the same DOM image changes machine.
   let releaseDiagnosis,diagnosing;const started=new Promise(resolve=>diagnosing=resolve),gate=new Promise(resolve=>releaseDiagnosis=resolve);let requests=0;
   const delayed='**/image?*path=delayed.png*';
   await page.route(delayed,async route=>{if(new URL(route.request().url()).searchParams.get('machine')==='host/offline')return route.continue();requests++;if(requests===2){diagnosing();await gate}await route.fulfill({status:503,json:{error:'old-context-must-not-appear'}})});
   await page.evaluate(tid=>{const node=bubble('assistant','![延迟](delayed.png)',document.getElementById('messages'),'late-image-test');node.id='late-image-test';setBubbleAttachments(node,[],tid,'host/device')},fixture.thread);
   await started;
   await page.evaluate(tid=>setBubbleAttachments(document.getElementById('late-image-test'),[],tid,'host/offline'),fixture.thread);
   await page.waitForFunction(()=>document.getElementById('late-image-test').textContent.includes('没有这台内网设备'));
   releaseDiagnosis();await page.waitForResponse(r=>r.url().includes('delayed.png')&&r.status()===503);
   assert(!(await page.locator('#late-image-test').innerText()).includes('old-context-must-not-appear'));
   assert((await page.locator('#late-image-test img').getAttribute('src')).includes('host%2Foffline'));
   await page.evaluate(()=>document.getElementById('late-image-test').remove());await page.unroute(delayed);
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
   await page.reload();await page.waitForFunction(()=>document.querySelector('img[data-local-image-path="测试 image.png"]')?.naturalWidth===320);
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/local-images-'+width+'.png',fullPage:true})}
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS 1280/390 actual scoped image, cleared browser cache, offline/reconnect retry SHA256, draft retention, aspect and reload; no models');
 }finally{
  if(browser)await browser.close();child.stdin.end(JSON.stringify({op:'stop'})+'\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
