const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// On a computer, Enter opens the send confirmation and a second Enter sends; phones keep Enter as a newline.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const posts=[],errors=[];
 const open=async options=>{
  const page=await browser.newPage(options);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(route.request().method()==='POST'){posts.push(route.request().postDataJSON());return route.fulfill({json:{job_id:'11111111111111111111111111111111',status:'waiting'}})}
   if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',status:{type:'idle'}}]}]}});
   if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
   return route.fulfill({json:{status:'waiting'}});
  });
  await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();await page.locator('details.project').getByRole('button',{name:'First',exact:true}).click();
  return page;
 };
 const dialogOpen=page=>page.locator('#confirmDialog').evaluate(e=>e.open);
 const keydown=(page,selector,init)=>page.locator(selector).evaluate((e,init)=>e.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true,...init})),init);

 const page=await open({viewport:{width:1280,height:800}});
 assert.match(await page.locator('#jobStatus').textContent(),/Enter 发送/,'the desktop hint names the Enter shortcut');

 // The new-task description stays multi-line: Enter is a newline there.
 await page.click('#newButton');await page.fill('#newTask','new task');await page.locator('#newTask').press('Enter');
 assert.equal(await page.locator('#newTask').inputValue(),'new task\n');assert.equal(await dialogOpen(page),false);
 await page.click('#newCancel');

 const alerts=[];page.on('dialog',dialog=>{alerts.push(dialog.message());dialog.dismiss()});
 await page.locator('#reply').press('Enter');
 assert.deepEqual(alerts,[],'a stray Enter in an empty reply box does not alert');assert.equal(await dialogOpen(page),false);

 await page.fill('#reply','hello');await page.locator('#reply').press('Shift+Enter');
 assert.equal(await page.locator('#reply').inputValue(),'hello\n','Shift+Enter adds a line');assert.equal(await dialogOpen(page),false);
 await keydown(page,'#reply',{isComposing:true});
 assert.equal(await dialogOpen(page),false,'Enter that commits an IME candidate does not send');

 await page.locator('#reply').press('Enter');
 assert.equal(await dialogOpen(page),true,'Enter opens the confirmation');
 assert.equal(await page.evaluate(()=>document.activeElement.id),'confirmText','the confirmation editor takes focus');
 await keydown(page,'#confirmText',{repeat:true});
 assert.equal(posts.length,0,'a held-down Enter does not skip the confirmation');
 await keydown(page,'#confirmText',{isComposing:true});
 assert.equal(posts.length,0,'IME Enter in the confirmation does not send');
 await page.locator('#confirmText').press('Shift+Enter');
 assert.equal(await page.locator('#confirmText').inputValue(),'hello\n','Shift+Enter adds a line in the confirmation');
 await page.locator('#confirmText').press('Enter');
 await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
 assert.equal(posts.length,1);assert.equal(posts[0].text,'hello');

 const phone=await open({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
 assert.doesNotMatch(await phone.locator('#jobStatus').textContent(),/Enter/,'phones keep the voice-input hint');
 await phone.fill('#reply','line');await phone.locator('#reply').press('Enter');
 assert.equal(await phone.locator('#reply').inputValue(),'line\n','Enter is a newline on phones');assert.equal(await dialogOpen(phone),false);

 assert.deepEqual(errors,[]);console.log('PASS: desktop Enter confirms then sends, Shift+Enter and IME Enter stay in the editor, held Enter does not skip confirmation, new task and phones keep newline');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
