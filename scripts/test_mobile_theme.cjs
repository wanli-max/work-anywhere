const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// The colour theme is chosen in Settings, applies at once and survives a reload; the themes are fixed, none follows the system.
// The four are the admin's redesign of 2026-12-08 (cd4aaea, ee9cdef): 晴空极光, 霓虹暗夜, 林间青雾, 琥珀暖橙, each with its own
// browser-bar colour.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:800}});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',status:{type:'idle'}}]}]}});
 return route.fulfill({json:{}});
 });
 const theme=()=>page.evaluate(()=>document.documentElement.dataset.theme);
 const token=name=>page.evaluate(name=>getComputedStyle(document.documentElement).getPropertyValue(name).trim(),name);
 const metaColor=()=>page.locator('meta[name="theme-color"]').getAttribute('content');
 const pick=value=>page.locator(`#settingsDialog input[name="theme"][value="${value}"]`).check();
 const choose=async value=>{await page.click('#settingsButton');await pick(value);await page.click('#settingsClose');};

 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.equal(await theme(),'gemini-light','Gemini light is the default');
 assert.equal(await metaColor(),'#eaf1fb');
 assert.equal(await token('--accent'),'#0b57d0');

 await page.click('#settingsButton');await pick('gemini-dark');
 assert.equal(await page.locator('#settingsDialog').evaluate(e=>e.open),true,'the dialog stays open after a pick');
 assert.equal(await theme(),'gemini-dark','a choice applies at once');
 assert.equal(await metaColor(),'#0b0d14');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-theme')),'gemini-dark');
 await page.click('#settingsClose');
 await page.reload();await page.waitForSelector('.project summary');
 assert.equal(await theme(),'gemini-dark','the choice survives a reload');
 await page.click('#settingsButton');
 assert.equal(await page.locator('#settingsDialog input[value="gemini-dark"]').isChecked(),true);
 await page.click('#settingsClose');

 assert.deepEqual(await page.locator('#settingsDialog input[name="theme"]').evaluateAll(list=>list.map(input=>input.value)),['gemini-light','gemini-dark','classic','orange']);
 assert.deepEqual(await page.locator('#settingsDialog .theme-option').evaluateAll(list=>list.map(label=>label.textContent.trim())),['晴空极光','霓虹暗夜','林间青雾','琥珀暖橙'],'the themes\' names');
 await choose('orange');
 assert.equal(await theme(),'orange');
 assert.equal(await metaColor(),'#eeeae3');
 assert.equal(await token('--accent'),'#aa4d32');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-theme')),'orange');

 await choose('classic');
 assert.equal(await theme(),'classic');
 assert.equal(await metaColor(),'#eaece3');
 assert.equal(await token('--accent'),'#2d6a4f','classic is the forest green of 林间青雾');
 await page.emulateMedia({colorScheme:'dark'});await page.waitForTimeout(100);
 assert.equal(await theme(),'classic','a fixed theme ignores the system setting');

 await page.evaluate(()=>localStorage.setItem('workanywhere-theme','bogus'));
 await page.reload();await page.waitForSelector('.project summary');
 assert.equal(await theme(),'gemini-light','an unknown stored value falls back to the default');
 await page.evaluate(()=>localStorage.setItem('workanywhere-theme','auto'));
 await page.emulateMedia({colorScheme:'dark'});
 await page.reload();await page.waitForSelector('.project summary');
 assert.equal(await theme(),'gemini-light','a stored auto from before falls back to the default too');
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
