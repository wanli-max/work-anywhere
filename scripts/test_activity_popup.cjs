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
 if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:firstModel,status:{type:'idle'}},{id:'22222222-2222-2222-2222-222222222222',title:'Second',model:'model-b',status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{status:'waiting'}});
 });

 await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 await page.fill('#reply','keep draft');
 await page.evaluate(()=>{projects[0].threads[0].status={type:'active'};completionUnread[projects[0].threads[1].id]='1';renderSidebar()});
 await page.click('#runningSummary');
 assert.equal(await page.locator('#activityItems .thread').count(),2);
 assert.match(await page.locator('#activityItems').innerText(),/First/);
 assert(await page.locator('#shell').evaluate(e=>e.classList.contains('chat-open')));
 await page.click('#activityClose');assert.equal(await page.locator('#reply').inputValue(),'keep draft');
 await page.click('#runningSummary');assert.match(await page.locator('#activityItems').innerText(),/Second/);
 await page.setViewportSize({width:320,height:700});
 const bounds=await page.locator('#activityDialog').boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=320);
 await page.screenshot({path:'artifacts/activity-popup.png'});
 await page.locator('#activityItems .thread').filter({hasText:'Second'}).click();assert.equal(await page.locator('#activityDialog').evaluate(e=>e.open),false);
 assert.equal(await page.locator('#threadTitle').innerText(),'Second');
 await page.click('#runningSummary');assert.equal(await page.locator('#activityItems .thread').count(),2);
 assert.equal(await page.locator('#notificationCount').innerText(),'0');
 assert.equal(await page.locator('#activityItems .done-dot').count(),0);
 await page.evaluate(()=>{projects.push({id:'other',name:'Other project',threads:Array.from({length:6},(_,i)=>({id:'extra'+i,title:'Recent '+i,updated_at:1700000000+i,status:{type:'idle'}}))});completionUnread.extra5='new';renderSidebar()});
 // 近期会话: sessions in descending time order; each says its state in a badge, not a dot.
 assert.deepEqual(await page.locator('#activityItems .thread-title').allTextContents(),['Recent 5','Recent 4','Recent 3','Recent 2','Recent 1','Recent 0','First','Second']);
 assert.equal(await page.locator('#activityItems .done-dot').count(),0);
 assert.deepEqual(await page.locator('#activityItems .completion-unread').allTextContents(),['已完成','运行中']);
 assert.equal(await page.locator('#notificationCount').innerText(),'1');assert.equal(await page.locator('#activityTitle').innerText(),'近期会话');
 assert.equal(await page.locator('#recentView').count(),0);
 await page.screenshot({path:'artifacts/activity-popup.png'});
 await page.keyboard.press('Escape');assert.equal(await page.locator('#activityDialog').evaluate(e=>e.open),false);
 await page.evaluate(()=>{projects[0].threads[0].status={type:'idle'};renderSidebar()});
 assert.equal(await page.locator('#runningLabel').innerText(),'最近');
 await page.click('#runningSummary');assert.equal(await page.locator('#activityItems .thread').count(),8);
 assert.equal(await page.locator('#notifications').count(),0);
 assert.deepEqual(errors,[]);console.log('PASS: filtered popups, draft preserved, navigation, read state, latest ten across projects, Escape, 320px fit');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
