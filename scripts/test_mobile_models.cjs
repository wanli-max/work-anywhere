const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});let posts=[],firstModel='model-a';const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'model-a',name:'Model A'},{id:'model-b',name:'Model B'}]}});
 if(route.request().method()==='POST'){posts.push(route.request().postDataJSON());return route.fulfill({json:{job_id:'11111111111111111111111111111111',status:'waiting'}})}
 if(path==='/api/codex/projects')return route.fulfill({json:{provider:'codex',projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:firstModel,status:{type:'idle'}},{id:'22222222-2222-2222-2222-222222222222',title:'Second',model:'model-b',status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{status:'waiting'}});
 });
 await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#modelSelect').options.length===2);
 assert.equal(await page.locator('#modelSelect').inputValue(),'model-a');
 await page.click('#modelButton');await page.click('#modelOptions [data-value="model-b"]');await page.fill('#reply','test queue');await page.click('#send');
 assert.equal(await page.locator('#confirmDialog select').count(),0);
 await page.check('input[name="deliveryMode"][value="queue"]');await page.click('#confirmSend');
 await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
 assert.deepEqual(posts[0],{text:'test queue',confirmed:true,model:'model-b',mode:'queue'});
 assert.equal(await page.locator('#modelSelect').inputValue(),'model-b');
 await page.click('#back');await page.locator('.project').getByRole('button',{name:'Second',exact:true}).click();assert.equal(await page.locator('#modelSelect').inputValue(),'model-b');
 await page.fill('#reply','default');await page.click('#send');await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);assert.equal(posts[1].model,'model-b');
 await page.click('#back');await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();assert.equal(await page.locator('#modelSelect').inputValue(),'model-b');
 await page.reload();await page.waitForFunction(()=>document.querySelector('#modelSelect').value==='model-b');
 firstModel='model-b';await page.evaluate(()=>loadProjects(true));assert.equal(await page.locator('#modelSelect').inputValue(),'model-b');
 firstModel='model-a';await page.evaluate(()=>loadProjects(true));assert.equal(await page.locator('#modelSelect').inputValue(),'model-a');
 await page.setViewportSize({width:320,height:700});assert(await page.evaluate(()=>document.documentElement.scrollWidth===320));
 await page.click('#back');await page.click('#newButton');await page.fill('#newTask','new task');await page.click('#newReview');await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);assert(!('model' in posts[2]));
 assert.deepEqual(errors,[]);console.log('PASS: actual current model, confirmation has no selector, queue payload, per-chat draft, desktop changes win, new chat default, 320px layout');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
