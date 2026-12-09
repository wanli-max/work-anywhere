const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// On the CLI workspace the model menu shows the 5-hour and the weekly quota as two rows, each with its own bar. The desktop
// workspace's menu has none, as on the admin's page (test_desktop_matches_admin.cjs).
// A row is shown only when its window has a number; either row at 80% or more turns that row and the model button's dot to the warning colour.
// Why a reading is old or missing is in the box's tooltip and, on the CLI workspace, in a short visible line under the rows.
// The composer's rings next to the model, one per window, are checked in test_mobile_quota_chip.cjs.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const at=iso=>Date.parse(iso)/1000;
 const win=(windowDurationMins,usedPercent,resetsAt)=>({windowDurationMins,...(usedPercent===undefined?{}:{usedPercent}),...(resetsAt?{resetsAt:at(resetsAt)}:{})});
 const both=(session,weekly)=>({rateLimitsByLimitId:{0:{limitName:'Codex',primary:session,secondary:weekly}}});
 const today='2026-12-05T09:05:00+08:00',later='2026-12-09T12:00:00+08:00';
 const cli={provider:'multi',providers:[{id:'claude',name:'Claude Code',ready:true}]};
 let workspace=cli,usage={},usageStatus=200,page;const errors=[];
 // A fresh browser per workspace: local and session storage from one workspace must not leak into the next.
 const open=async()=>{
 const context=await browser.newContext({viewport:{width:1280,height:800},timezoneId:'Asia/Singapore'});
 page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
 await page.clock.setFixedTime(new Date('2026-12-05T08:00:00+08:00'));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname,provider=workspace.provider==='multi'?{provider:'claude'}:{};
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'model-a',name:'Model A'}]}});
 if(path==='/api/codex/usage')return route.fulfill({status:usageStatus,json:usageStatus===200?usage:{error:'boom'}});
 if(path==='/api/codex/projects')return route.fulfill({json:{...workspace,projects:[{id:'p',name:'Project',...provider,threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:'model-a',...provider,status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');
 };
 const setUsage=async(payload,status=200)=>{usage=payload;usageStatus=status;await page.waitForFunction(()=>!usageBusy);await page.evaluate(()=>loadUsage(true))};
 const view=()=>page.evaluate(()=>{
  const probe=document.body.appendChild(document.createElement('i'));probe.style.color='var(--warn)';const warn=getComputedStyle(probe).color;probe.remove();
  const box=document.querySelector('#usageDetail');
  return {hidden:getComputedStyle(box).display==='none',title:box.title,pill:document.querySelector('#modelButton').classList.contains('quota-warning'),
   rows:[...box.querySelectorAll('.usage-row')].filter(row=>getComputedStyle(row).display!=='none').map(row=>{
    const bar=row.querySelector('[role="progressbar"]');if(!bar)return {text:row.textContent.replace(/\s+/g,' ').trim(),bar:null,warn:null};
    const fill=bar.firstElementChild,texts=[...row.querySelectorAll('span')].filter(e=>e!==fill&&e.textContent);
    return {text:row.textContent.replace(/\s+/g,' ').trim(),bar:[bar.getAttribute('aria-label'),bar.getAttribute('aria-valuenow'),bar.getAttribute('aria-valuemin'),bar.getAttribute('aria-valuemax'),fill.style.width],
     warn:[texts.every(e=>getComputedStyle(e).color===warn),getComputedStyle(fill).backgroundColor===warn]};
   })};
 });
 const row=(text,label,value,width=value+'%',warn=false)=>({text,bar:[label,String(value),'0','100',width],warn:[warn,warn]});
 // A tool without one of the two limits (Codex reports only a weekly one) still shows that row, saying so.
 const none=label=>({text:label+' 无此限制',bar:null,warn:null});

 usage=both(win(300,15,today),win(10080,50,later));
 await open();await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#usageDetail .usage-row'));
 assert.deepEqual(await view(),{hidden:false,title:'',pill:false,rows:[row('5 小时额度 已用 15% 09:05 重置','5 小时额度',15),row('周额度 已用 50% 12月9日 12:00 重置','周额度',50)]},'both windows: 5-hour first, then weekly, each with its bar');

 await setUsage(both(undefined,win(10080,50,later)));
 assert.deepEqual((await view()).rows,[none('5 小时额度'),row('周额度 已用 50% 12月9日 12:00 重置','周额度',50)],'only the weekly window: the 5-hour row says there is no such limit');
 await setUsage(both(win(300,15,today)));
 assert.deepEqual((await view()).rows,[row('5 小时额度 已用 15% 09:05 重置','5 小时额度',15),none('周额度')],'only the 5-hour window');
 await setUsage(both(win(300,undefined,today),win(10080,undefined,later)));
 assert.deepEqual(await view(),{hidden:true,title:'',pill:false,rows:[]},'windows without a number are not shown');
 await setUsage({rateLimitsByLimitId:{}});
 assert.equal((await view()).hidden,true,'no windows hide the whole box');

 await setUsage(both(win(300,85,today),win(10080,50,later)));
 assert.deepEqual(await view(),{hidden:false,title:'',pill:true,rows:[row('5 小时额度 已用 85% 09:05 重置','5 小时额度',85,'85%',true),row('周额度 已用 50% 12月9日 12:00 重置','周额度',50)]},'only the 5-hour row warns, and the pill shows the dot');
 await setUsage(both(win(300,10,today),win(10080,80,later)));
 assert.deepEqual(await view(),{hidden:false,title:'',pill:true,rows:[row('5 小时额度 已用 10% 09:05 重置','5 小时额度',10),row('周额度 已用 80% 12月9日 12:00 重置','周额度',80,'80%',true)]},'80% on the weekly row warns too');
 await setUsage(both(win(300,79,today),win(10080,79,later)));
 assert.equal((await view()).pill,false,'below 80% on both rows: no dot');

 await setUsage(both(win(300,15,'2026-12-06T00:30:00+08:00'),win(10080,50)));
 assert.deepEqual((await view()).rows.map(r=>r.text),['5 小时额度 已用 15% 12月6日 00:30 重置','周额度 已用 50%'],'another day shows month and day; no resetsAt shows no reset part');
 await setUsage(both(win(300,130,today),win(10080,-5,later)));
 assert.deepEqual((await view()).rows.map(r=>r.bar),[['5 小时额度','100','0','100','100%'],['周额度','0','0','100','0%']],'the bar is clamped to 0-100');

 await setUsage({rateLimitsByLimitId:{0:{limitName:'Claude',primary:win(300,15,today)},1:{limitName:'Claude',primary:win(10080)},2:{limitName:'Claude',primary:win(10080,50,later)},3:{limitName:'Claude · Fable',primary:win(10080,13,later)}}});
 assert.deepEqual((await view()).rows.map(r=>r.text),['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置'],'the first weekly window with a number wins; scoped ones are left out');

 // The reason a reading is old or missing is a visible line under the rows (a tooltip never shows on a phone), as Gemini's is.
 const note=()=>page.evaluate(()=>{const line=document.querySelector('#usageDetail .usage-note');return line&&getComputedStyle(line).display!=='none'?line.textContent:null});
 await setUsage({...both(win(300,15,today),win(10080,50,later)),stale:true});
 assert.equal((await view()).title,'额度为上次读取结果，刷新暂未成功','a stale read is explained on the whole box');
 assert.equal(await note(),'（未能刷新）额度为上次读取结果','and in a short visible line');
 await setUsage({...both(win(300,15,today),win(10080,50,later)),stale:true,error:'Codex 额度刷新失败，请检查设备登录状态'});
 assert.equal(await note(),'（未能刷新）Codex 额度刷新失败，请检查设备登录状态','the bridge\'s error says why');
 await setUsage({...both(win(300,15,today),win(10080,50,later)),error:'Codex 额度正在读取'});
 assert.equal((await view()).title,'Codex 额度正在读取');
 assert.equal(await note(),null,'fresh numbers need no line');
 await setUsage({rateLimitsByLimitId:{},error:'Codex 额度正在读取'});
 assert.deepEqual([(await view()).hidden,await note()],[false,'Codex 额度正在读取'],'no numbers yet: the box says so');
 await setUsage({},500);
 assert.equal((await view()).title,'额度暂时无法读取：boom','a failed read is explained on the whole box, with the reason');
 assert.equal(await note(),'额度暂时无法读取：boom','and in a visible line');

 await setUsage(both(win(300,85,today),win(10080,50,'2026-12-31T23:59:00+08:00')));
 for(const width of [390,320]){
  await page.setViewportSize({width,height:844});
  await page.click('#modelButton');await page.locator('#modelMenu').evaluate(e=>Promise.all(e.getAnimations().map(a=>a.finished)));
  const layout=await page.evaluate(()=>{
   const box=document.querySelector('#usageDetail'),menu=document.querySelector('#modelMenu');
   const lines=[...box.querySelectorAll('.usage-row')].map(row=>{const spans=[...row.children].filter(e=>e.tagName==='SPAN').map(e=>e.getBoundingClientRect());return {count:spans.length,oneLine:spans.every(r=>Math.abs(r.top-spans[0].top)<1&&r.height<24),inside:spans.every(r=>r.right<=box.getBoundingClientRect().right)}});
   return {lines,box:box.scrollWidth<=box.clientWidth,menu:menu.scrollWidth<=menu.clientWidth,page:document.documentElement.scrollWidth};
  });
  assert.deepEqual(layout,{lines:[{count:3,oneLine:true,inside:true},{count:3,oneLine:true,inside:true}],box:true,menu:true,page:width},`each row stays on one line at ${width}px`);
  await page.keyboard.press('Escape');
 }

 workspace={provider:'multi',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}]};usageStatus=200;
 usage={usageByProvider:{claude:{rateLimitsByLimitId:{0:{limitName:'Claude',primary:win(300,15,today)},1:{limitName:'Claude',primary:win(10080,50,later)},2:{limitName:'Claude · Fable',primary:win(10080,13,later)}}},codex:both(win(300,30,today),win(10080,85,later))}};
 await page.context().close();await open();
 await page.waitForFunction(()=>document.querySelector('#usageDetail .usage-row'));
 assert.deepEqual((await view()).rows.map(r=>r.text),['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置'],'the CLI workspace shows the picked tool');
 await page.locator('#providerSwitch [data-provider="codex"]').click();
 assert.deepEqual(await view(),{hidden:false,title:'',pill:true,rows:[row('5 小时额度 已用 30% 09:05 重置','5 小时额度',30),row('周额度 已用 85% 12月9日 12:00 重置','周额度',85,'85%',true)]},'switching tool switches the quota');
 await page.locator('#providerSwitch [data-provider="claude"]').click();
 assert.equal((await view()).pill,false);
 assert.deepEqual(errors,[]);console.log('PASS: two quota rows with their own bars, per-row warning, reset times, first window wins, tooltips and visible notes, one line at 390/320, per tool');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
