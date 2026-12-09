const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// The page must not open a conversation or expand a project group the user has left or collapsed.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 const listing={projects:[{id:'p',name:'Project',threads:[
  {id:'11111111-1111-1111-1111-111111111111',title:'First',status:{type:'idle'}},
  {id:'22222222-2222-2222-2222-222222222222',title:'Second',status:{type:'idle'}}]}]};
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/projects')return route.fulfill({json:listing});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[{id:'m',role:'assistant',text:'hello'}],next_cursor:null}});
 return route.fulfill({json:{}});
 });
 const chatOpen=()=>page.locator('#shell').evaluate(e=>e.classList.contains('chat-open'));
 const groupOpen=()=>page.locator('details.project').evaluate(e=>e.open);

 await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();
 await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 assert.equal(await chatOpen(),true);
 // A page reload while a conversation is open still restores it.
 await page.reload();await page.waitForSelector('[data-message-id="m"]');
 assert.equal(await chatOpen(),true,'reloading inside a conversation restores it');

 await page.click('#back');assert.equal(await chatOpen(),false);
 await page.click('#refresh');await page.waitForTimeout(400);
 assert.equal(await chatOpen(),false,'refreshing the list must not reopen the last conversation');
 await page.reload();await page.waitForSelector('.project summary');await page.waitForTimeout(400);
 assert.equal(await chatOpen(),false,'reloading the list must not reopen the last conversation');

 await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'Second',exact:true}).click();
 await page.click('#back');
 assert.equal(await groupOpen(),true);
 await page.locator('.project summary').click();assert.equal(await groupOpen(),false);
 listing.projects[0].threads[0].title='First renamed';
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>projects[0]?.threads[0]?.title==='First renamed');await page.waitForTimeout(200);
 assert.equal(await groupOpen(),false,'a project group the user collapsed stays collapsed after a list update');
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
