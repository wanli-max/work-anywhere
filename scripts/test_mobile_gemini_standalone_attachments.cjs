// Actual API/relay/standalone HTTP and assets, synthetic completion only.
const {spawn}=require('child_process'),readline=require('readline'),assert=require('assert'),fs=require('fs'),crypto=require('crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn('python',['-u','scripts/test_gemini_standalone_attachments.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;child.stderr.on('data',s=>stderr+=s);
 try{
  const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr)),15000);readline.createInterface({input:child.stdout}).once('line',line=>{clearTimeout(timer);resolve(JSON.parse(line))})});
  const base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/',httpOnly:true}]);
   const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));page.setDefaultTimeout(9000);
   await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','gemini'));
   await page.goto(base);await page.locator('.thread').filter({hasText:'hello'}).first().click();
   await page.locator('#attachmentAdd').click();const [photoPicker]=await Promise.all([page.waitForEvent('filechooser'),page.locator('#attachmentPhoto').click()]);
   await photoPicker.setFiles({name:'selected synthetic.png',mimeType:'image/png',buffer:Buffer.from(fixture.png,'base64')});
   await page.waitForFunction(()=>composerImages()[0]?.data);
   assert.equal(await page.locator('.attachment-delivery-hint').count(),0,'selected photo has no technical delivery hint');
   assert(!await page.locator('#imageAttachments').innerText().then(text=>text.includes('文件工具')));
   await page.locator('[aria-label="删除图片"]').click();
   await page.evaluate(png=>{const data=new DataTransfer();data.items.add(new File([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'pasted.png',{type:'image/png'}));document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))},fixture.png);
   await page.waitForFunction(()=>composerImages()[0]?.data);assert.equal(await page.locator('.attachment-delivery-hint').count(),0);await page.locator('[aria-label="删除图片"]').click();
   const aid=crypto.randomBytes(16).toString('hex'),text='  standalone 原文 '+width+'  ';
   const response=await context.request.post(base+'/api/codex/threads/'+fixture.thread+'/turns?machine=host',{data:{confirmed:true,mode:'queue',text,images:[{id:aid,name:'图片.png',data:'data:image/png;base64,'+fixture.png}]}});
   assert.equal(response.status(),202);const job=await response.json();assert.equal(job.attachments[0].delivery,'file_tool');
   await page.reload();await page.locator('[data-job-id="'+job.job_id+'"]').waitFor();
   child.stdin.write(JSON.stringify({op:'complete',job:job.job_id})+'\n');
   await page.reload();await page.waitForFunction(aid=>Array.from(document.images).some(img=>img.src.includes('/attachments/'+aid)&&img.naturalWidth===320),aid);
   const message=page.locator('[data-message-id="'+job.job_id+':user"]');
   assert.equal((await message.locator('.message-body').innerText()).trim(),text.trim());assert(!(await message.innerText()).includes('文件工具'),'history omits internal delivery explanation');
   const image=message.locator('img'),url=await image.getAttribute('src');
   assert.deepEqual(await (await context.request.get(base+url)).body(),Buffer.from(fixture.png,'base64'));
   await image.scrollIntoViewIfNeeded();const bounds=await image.boundingBox();assert(bounds.width<=width&&Math.abs(bounds.width/bounds.height-320/180)<.02);
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/gemini-standalone-'+width+'.png',fullPage:true})}
   await page.reload();await page.waitForFunction(aid=>Array.from(document.images).some(img=>img.src.includes('/attachments/'+aid)&&img.naturalWidth===320),aid);
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS standalone Gemini 1280/390 structured queue/history images, exact bytes, refresh, no technical delivery hint; no models');
 }catch(e){console.error(stderr.slice(-1800));throw e}
 finally{if(browser)await browser.close();child.stdin.end('{"op":"stop"}\n');await new Promise(resolve=>{if(child.exitCode!==null)return resolve();const timer=setTimeout(()=>{child.kill();resolve()},8000);child.once('exit',()=>{clearTimeout(timer);resolve()})})}
})().catch(e=>{console.error(e);process.exitCode=1});
