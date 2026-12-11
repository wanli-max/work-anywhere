// Actual isolated API -> relay -> desktop bridge; only native history rows are synthetic.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_legacy_image_bindings.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);const queue=[],waiters=[];
 readline.createInterface({input:child.stdout}).on('line',line=>{const value=JSON.parse(line);if(waiters.length)waiters.shift()(value);else queue.push(value)});
 const next=()=>queue.length?Promise.resolve(queue.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);waiters.push(value=>{clearTimeout(timer);resolve(value)})});
 const command=async op=>{const response=next();child.stdin.write(JSON.stringify({op})+'\n');return response};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  fs.mkdirSync('artifacts/legacy-native-view',{recursive:true});
  for(const width of [1280,390]){
   const missing=!!process.env.LEGACY_SOURCE_MISSING;
   const messageId=width===390&&missing?(await command('new_missing')).message_id:'legacy-turn:legacy-receipt';
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage();const errors=[];page.on('pageerror',error=>errors.push(error.message));
   await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
   await page.goto(base);await page.getByRole('button',{name:'legacy original',exact:true}).click();
   const row=page.locator('[data-message-id="'+messageId+'"]');
   if(missing){
    await row.getByRole('status').filter({hasText:'不存在'}).waitFor();
    assert.equal(await row.locator('img').count(),0);
    assert.equal(await row.locator('.message-body').innerText(),'原话保留');
    assert(!(await row.innerText()).includes('.config'));
    await page.screenshot({path:'artifacts/legacy-native-view/unavailable-'+width+'.png',animations:'disabled'});
    await command('restore_source');await page.reload();
   }
   await row.locator('.message-attachments img').waitFor();
   await page.waitForFunction(mid=>document.querySelector('[data-message-id="'+mid+'"] img')?.naturalWidth===320,messageId);
   assert.equal(await row.locator('.message-body').innerText(),'原话保留');
   assert(!(await row.innerText()).includes('[用户粘贴的图片]'));assert(!(await row.innerText()).includes('.config'));
   const image=await row.locator('img').getAttribute('src');
   const response=await context.request.get(new URL(image,base).href);assert.equal(response.status(),200);
   assert.deepEqual(await response.body(),Buffer.from(fixture.png,'base64'));
   let fileUrl;
   if(fixture.mixed){
    const download=row.getByRole('link',{name:'下载 mixed-note.txt',exact:true});
    await download.waitFor();fileUrl=new URL(await download.getAttribute('href'),base).href;
    const file=await context.request.get(fileUrl);assert.equal(file.status(),200);
    assert.deepEqual(await file.body(),Buffer.from(fixture.file,'base64'));
    assert(!(await row.innerText()).includes('[用户上传的文件]'));
   }
   if(width===1280)await command('remove_source');
   await page.reload();await page.waitForFunction(mid=>document.querySelector('[data-message-id="'+mid+'"] img')?.naturalWidth===320,messageId);
   assert.equal(await row.locator('.message-body').innerText(),'原话保留');
   if(fixture.mixed){const file=await context.request.get(fileUrl);assert.equal(file.status(),200);assert.deepEqual(await file.body(),Buffer.from(fixture.file,'base64'))}
   const exported=await command('export');assert.equal(exported.text,'原话保留');assert.equal(exported.assets,fixture.mixed?2:1);
   await page.screenshot({path:'artifacts/legacy-native-view/history-'+(fixture.mixed?'mixed-':'')+width+'.png',animations:'disabled'});
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('Legacy native imageView proof: actual image bytes, original text, source-offline reload and export passed at 1280/390.');
 }finally{
  if(browser)await browser.close();child.stdin.end('{"op":"stop"}\n');
  await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},5000);child.once('exit',()=>{clearTimeout(timer);resolve()})});
 }
})().catch(error=>{console.error(error);process.exitCode=1});
