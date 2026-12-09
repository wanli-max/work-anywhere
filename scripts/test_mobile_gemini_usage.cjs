const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// Gemini's quota box: a failed or signed-out read is said in a visible line, not only in a tooltip, even before any number was read.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const at=iso=>Date.parse(iso)/1000;
 const win=(windowDurationMins,usedPercent,resetsAt)=>({windowDurationMins,usedPercent,...(resetsAt?{resetsAt:at(resetsAt)}:{})});
 const today='2026-12-05T09:05:00+08:00',later='2026-12-09T12:00:00+08:00';
 const gemini=(extra={})=>({rateLimitsByLimitId:{'gemini-models':{limitName:'Gemini',primary:win(300,15,today),secondary:win(10080,50,later)}},...extra});
 const signedOut={stale:true,signedOut:true,error:'Gemini 未登录，请在设备上运行 agy 登录',reason:'Error: Please sign in to view account usage.'};
 let usage={},page;const errors=[];
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}];
 const context=await browser.newContext({viewport:{width:390,height:844},timezoneId:'Asia/Singapore'});
 page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
 await page.clock.setFixedTime(new Date('2026-12-05T08:00:00+08:00'));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','gemini')});
 await page.route('**/*',async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'default',name:'Gemini 默认',provider:'gemini'}]}});
  if(path==='/api/codex/usage')return route.fulfill({json:usage});
  if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',providers,projects:[{id:'g',name:'Project',provider:'gemini',root:'/p',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:'default',provider:'gemini',status:{type:'idle'}}]}]}});
  if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{}});
 });
 const setUsage=async payload=>{usage={usageByProvider:payload};await page.waitForFunction(()=>!usageBusy);await page.evaluate(()=>loadUsage(true));await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))))};
 const view=()=>page.evaluate(()=>{
  const box=document.querySelector('#usageDetail'),note=box.querySelector('.usage-note');
  return {hidden:getComputedStyle(box).display==='none',title:box.title,rows:[...box.querySelectorAll('.usage-row')].map(row=>row.textContent.replace(/\s+/g,' ').trim()),
   note:note&&getComputedStyle(note).display!=="none"?note.textContent:null};
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>activeProvider==='gemini');
 await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();

 await setUsage({gemini:{rateLimitsByLimitId:{},...signedOut}});
 assert.deepEqual(await view(),{hidden:false,title:'Error: Please sign in to view account usage.',rows:[],note:'Gemini 未登录，请在设备上运行 agy 登录'},'signed out before any read: one visible line says so');
 await setUsage({gemini:{rateLimitsByLimitId:{},stale:true,signedOut:false,error:'Gemini 额度刷新失败：backend unavailable',reason:'Error: backend unavailable'}});
 assert.deepEqual((await view()).note,'Gemini 额度刷新失败：backend unavailable','any other failure shows its reason');
 await setUsage({gemini:gemini()});
 assert.deepEqual(await view(),{hidden:false,title:'',rows:['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置'],note:null},'a good read: numbers, no note');
 await setUsage({gemini:gemini({stale:true,signedOut:false,error:'Gemini 额度刷新失败：backend unavailable',reason:'Error: backend unavailable'})});
 assert.deepEqual(await view(),{hidden:false,title:'Error: backend unavailable',rows:['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置'],note:'（未能刷新）Gemini 额度刷新失败：backend unavailable'},'old numbers stay, with a visible hint');
 await setUsage({gemini:gemini(signedOut)});
 assert.equal((await view()).note,'（未能刷新）Gemini 未登录，请在设备上运行 agy 登录','old numbers while signed out still say how to sign in');
 await setUsage({gemini:gemini({error:'Gemini 额度正在读取'})});
 assert.equal((await view()).note,null,'a first read in progress next to numbers needs no hint');

 // A window whose reset time has passed was refilled: its old percent would mislead until the next read.
 await setUsage({gemini:{rateLimitsByLimitId:{'gemini-models':{limitName:'Gemini',primary:win(300,85,'2026-12-05T07:59:00+08:00'),secondary:win(10080,50,later)}}}});
 assert.deepEqual((await view()).rows,['5 小时额度 待更新','周额度 已用 50% 12月9日 12:00 重置'],'a window past its reset time waits for the next read');
 assert.deepEqual(await page.evaluate(()=>[document.querySelector('#usageDetail .usage-row [role="progressbar"]').getAttribute('aria-valuenow'),document.querySelector('#usageDetail .usage-row').classList.contains('warning'),document.querySelector('#modelButton').classList.contains('quota-warning')]),['0',false,false],'its bar is empty and it does not warn');
 await page.evaluate(()=>renderUsage({usageByProvider:{claude:{rateLimitsByLimitId:{0:{limitName:'Claude',primary:{windowDurationMins:300,usedPercent:40,resetsAt:Date.parse('2026-12-05T07:00:00+08:00')/1000}}}}}},'claude'));
 assert.deepEqual((await view()).rows,['5 小时额度 待更新','周额度 无此限制'],'the same for every tool');

 // Claude models offered through agy have their own quota group: its rows follow Gemini's, labelled, once used; picked by group, not position.
 const third={limitName:'Claude/GPT',group:'Claude and GPT models',extra:true,primary:win(300,40,today),secondary:win(10080,90,later)};
 await setUsage({gemini:{rateLimitsByLimitId:{'claude-and-gpt-models':third,'gemini-models':gemini().rateLimitsByLimitId['gemini-models']}}});
 assert.deepEqual((await view()).rows,['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置','Claude/GPT 5 小时额度 已用 40% 09:05 重置','Claude/GPT 周额度 已用 90% 12月9日 12:00 重置'],'Gemini first, then the labelled Claude/GPT rows');
 assert.deepEqual(await page.evaluate(()=>[...document.querySelectorAll('#usageDetail .usage-row [role="progressbar"]')].map(bar=>bar.getAttribute('aria-label'))),['5 小时额度','周额度','Claude/GPT 5 小时额度','Claude/GPT 周额度']);
 await setUsage({gemini:{rateLimitsByLimitId:{'claude-and-gpt-models':third}}});
 assert.deepEqual((await view()).rows,['Claude/GPT 5 小时额度 已用 40% 09:05 重置','Claude/GPT 周额度 已用 90% 12月9日 12:00 重置'],'without a Gemini group, nothing else takes its place');

 // Claude and Codex say it in the same visible line (test_mobile_usage.cjs).
 await page.evaluate(()=>renderUsage({usageByProvider:{claude:{rateLimitsByLimitId:{},error:'Claude 额度正在读取'}}},'claude'));
 assert.deepEqual(await view(),{hidden:false,title:'Claude 额度正在读取',rows:[],note:'Claude 额度正在读取'},'other tools say it too');

 for(const width of [390,320]){
  await setUsage({gemini:{rateLimitsByLimitId:{...gemini().rateLimitsByLimitId,'claude-and-gpt-models':{...third,secondary:win(10080,90,'2026-12-31T23:59:00+08:00')}},stale:true,signedOut:false,error:'Gemini 额度刷新失败：'+'backend unavailable '.repeat(6),reason:'x'}});
  await page.setViewportSize({width,height:844});
  await page.click('#modelButton');await page.locator('#modelMenu').evaluate(e=>Promise.all(e.getAnimations().map(a=>a.finished)));
  await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
  const layout=await page.evaluate(()=>{const box=document.querySelector('#usageDetail'),note=box.querySelector('.usage-note').getBoundingClientRect(),inner=box.getBoundingClientRect();
   const lines=[...box.querySelectorAll('.usage-row')].map(row=>{const spans=[...row.children].filter(e=>e.tagName==='SPAN').map(e=>e.getBoundingClientRect());return spans.length===3&&spans.every(r=>Math.abs(r.top-spans[0].top)<1&&r.height<24&&r.right<=inner.right)});
   return {lines,inside:note.left>=inner.left&&note.right<=inner.right,box:box.scrollWidth<=box.clientWidth,page:document.documentElement.scrollWidth}});
  assert.deepEqual(layout,{lines:[true,true,true,true],inside:true,box:true,page:width},`four rows on one line each and a long note wrapping inside the box at ${width}px`);
  await page.keyboard.press('Escape');
 }
 assert.deepEqual(errors,[]);console.log('PASS: Gemini quota failures and sign-in are shown in a visible line; old numbers get a hint; refilled windows wait; Claude/GPT rows by group; other tools unchanged; fits at 390/320');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
