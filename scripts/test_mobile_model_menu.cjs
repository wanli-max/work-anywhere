const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// The model is picked from a pill inside the composer: the menu lists the models, marks the current one and remembers the choice per chat.
// This is the desktop workspace (no 'multi' provider), the admin's page: the quota is his weekly ring beside the pill, not rows in the menu.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:800}});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const now=Math.floor(Date.now()/1000);
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'model-a',name:'Model A'},{id:'model-b',name:'Model B'},{id:'model-c',name:'Model C'}]}});
 if(path==='/api/codex/usage')return route.fulfill({json:{rateLimitsByLimitId:{a:{primary:{usedPercent:85,windowDurationMins:10080},secondary:{windowDurationMins:300,resetsAt:now+3600}}}}});
 if(path==='/api/codex/projects')return route.fulfill({json:{provider:'codex',projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:'model-a',status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{}});
 });
 const label=()=>page.locator('#modelButtonLabel').textContent();
 const expanded=()=>page.locator('#modelButton').getAttribute('aria-expanded');
 const focused=()=>page.evaluate(()=>document.activeElement?.id||document.activeElement?.dataset?.value||'');
 const item=value=>page.locator(`#modelOptions [role="menuitemradio"][data-value="${value}"]`);

 await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#modelButtonLabel')?.textContent==='Model A');
 assert((await page.locator('#modelSelect').boundingBox()).width<=1,'the native select is only the state holder');
 assert.equal(await page.locator('#modelMenu').isVisible(),false);
 assert.equal(await expanded(),'false');

 await page.click('#modelButton');
 assert.equal(await page.locator('#modelMenu').isVisible(),true,'the pill opens the menu');
 assert.equal(await expanded(),'true');
 assert.deepEqual(await page.locator('#modelOptions [role="menuitemradio"]').allTextContents(),['Model A','Model B','Model C']);
 assert.equal(await item('model-a').getAttribute('aria-checked'),'true','the current model is checked');
 assert.equal(await item('model-b').getAttribute('aria-checked'),'false');
 // The admin's desktop rings (f60d4e1): 周 and 5H inside hollow rings, the remaining share as the ring's value.
 await page.waitForFunction(()=>document.querySelector('#usage .weekly-ring'));
 assert.deepEqual(await page.locator('#usageDetail .usage-row').evaluateAll(rows=>rows.map(r=>r.querySelector('.usage-label').textContent+' '+r.querySelector('.usage-used').textContent)),['5 小时额度 无此限制','周额度 已用 85%'],'the menu details both windows (the admin\'s 1c726df)');
 assert.deepEqual(await page.locator('#usage .usage-week.warning .weekly-ring').evaluateAll(rings=>rings.map(r=>[r.getAttribute('aria-label'),r.getAttribute('aria-valuenow'),r.innerText])),[['本周剩余额度','15','周']],'85% used leaves 15% on the weekly ring, which warns; the 5-hour window without a number has no ring');
 assert.equal(await page.locator('#modelButton').evaluate(e=>e.classList.contains('quota-warning')),true,'and puts the warning dot on the pill');

 await item('model-b').click();
 assert.equal(await page.locator('#modelMenu').isVisible(),false,'a pick closes the menu');
 assert.equal(await expanded(),'false');
 assert.equal(await label(),'Model B');
 assert.equal(await page.locator('#modelSelect').inputValue(),'model-b');
 assert.equal(await page.evaluate(()=>modelPreference(selectedThread.id)),'model-b','the choice is remembered for this chat');
 assert.equal(await focused(),'modelButton','focus returns to the pill');

 await page.keyboard.press('Enter');
 await page.waitForFunction(()=>!document.querySelector('#modelMenu').classList.contains('hidden'));
 assert.equal(await focused(),'model-b','the checked model takes focus');
 await page.keyboard.press('ArrowDown');assert.equal(await focused(),'model-c');
 await page.keyboard.press('ArrowDown');assert.equal(await focused(),'model-a','arrows wrap around');
 await page.keyboard.press('Escape');
 assert.equal(await page.locator('#modelMenu').isVisible(),false,'Escape closes');
 assert.equal(await focused(),'modelButton');

 await page.click('#modelButton');await page.mouse.click(640,120);
 assert.equal(await page.locator('#modelMenu').isVisible(),false,'a click outside closes');

 await page.setViewportSize({width:390,height:844});
 await page.click('#modelButton');
 await page.locator('#modelMenu').evaluate(e=>Promise.all(e.getAnimations().map(a=>a.finished)));
 const sheet=await page.locator('#modelMenu').evaluate(e=>{const s=getComputedStyle(e),r=e.getBoundingClientRect();return {position:s.position,bottom:Math.round(r.bottom),left:Math.round(r.left),width:Math.round(r.width)}});
 assert.deepEqual(sheet,{position:'fixed',bottom:844,left:0,width:390},'on a phone the menu is a bottom sheet');
 assert.equal(await page.locator('#modelBackdrop').isVisible(),true);
 await page.locator('#modelBackdrop').click({position:{x:20,y:20}});
 assert.equal(await page.locator('#modelMenu').isVisible(),false,'tapping the backdrop closes the sheet');
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
