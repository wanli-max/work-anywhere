const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// On the CLI workspace, next to the model button the composer shows the selected tool's quota. Since the admin's c02a7db
// (2026-12-08) these are his two hollow rings, 周 and 5H, filled with what is left (#usage, as on his desktop page:
// test_desktop_matches_admin.cjs), for the tool's own windows only: an extra group (agy's Claude/GPT models) never stands in,
// a window the tool doesn't have (Codex's 5-hour) has no ring, one past its reset is full until the next read. 20% or less
// left turns that ring orange, and the model button's dot warns when any window in the menu runs low (80% used). The full
// reading is the accessible name and tooltip; tapping the rings opens the model menu with the details (each window used,
// 待更新, 无此限制). With no number the CLI's own #quota says why in their place (暂无额度数据 here; every reason, machine
// switches and tools in test_mobile_quota_always.cjs). On a phone the compact row (14397b3) gives the model name a line of
// its own above the rings; on a wider row short of room the rings only go last, so nothing overlaps and the name stays whole.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const at=iso=>Date.parse(iso)/1000;
 const win=(windowDurationMins,usedPercent,resetsAt)=>({windowDurationMins,...(usedPercent===undefined?{}:{usedPercent}),...(resetsAt?{resetsAt:at(resetsAt)}:{})});
 const both=(session,weekly)=>({rateLimitsByLimitId:{0:{limitName:'Claude',primary:session,secondary:weekly}}});
 const today='2026-12-05T09:05:00+08:00',later='2026-12-09T12:00:00+08:00',past='2026-12-05T07:00:00+08:00';
 const idle='11111111-1111-1111-1111-111111111111',busy='22222222-2222-2222-2222-222222222222';
 let usage=both(win(300,15,today),win(10080,50,later)),usageFails=false;const errors=[];
 const serve=async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'claude-opus-5-5',name:'Opus 5.5'}]}});
  if(path==='/api/codex/usage')return route.fulfill(usageFails?{status:500,json:{error:'boom'}}:{json:{usageByProvider:{claude:usage}}});
  if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',multi_provider:true,providers:[{id:'claude',ready:true}],projects:[{id:'p',name:'Project',provider:'claude',threads:[
   {id:idle,title:'First',model:'claude-opus-5-5',provider:'claude',status:{type:'idle'}},
   {id:busy,title:'Running',model:'claude-opus-5-5',provider:'claude',status:{type:'active'},runtime_phase:'running'}]}]}});
  if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{}});
 };
 const start=async viewport=>{
  const context=await browser.newContext({viewport,timezoneId:'Asia/Singapore'}),page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
  await page.clock.setFixedTime(new Date('2026-12-05T08:00:00+08:00'));
  // 运行中发送 · 排队, for the composer's widest label (排队发送) while a turn runs.
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-running-send','queued')});
  await page.route('**/*',serve);await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  return {context,page};
 };
 // What is shown is checked on a wide row; how the rings give way on narrow ones is checked further down.
 const {page}=await start({width:1280,height:900});
 const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const frames=(p=page)=>p.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const setUsage=async payload=>{usage=payload;await page.waitForFunction(()=>!usageBusy);await page.evaluate(()=>loadUsage(true));await frames()};
 // What the rings show: per ring its state, its label and what is left; the model button's dot; whether #quota shows a reason.
 const rings=(p=page)=>p.evaluate(()=>{
  const box=document.querySelector('#usage'),shown=getComputedStyle(box).display!=='none'&&box.getBoundingClientRect().width>0;
  return {shown,items:shown?[...box.querySelectorAll('.usage-week')].map(week=>{const ring=week.querySelector('.weekly-ring');
   return {state:week.classList.contains('warning')?'warning':'',label:ring.innerText.trim(),left:ring.getAttribute('aria-valuenow')}}):[],
   dot:document.querySelector('#modelButton').classList.contains('quota-warning'),reason:document.querySelector('#quota').childElementCount>0};
 });
 const menuRows=()=>page.evaluate(()=>[...document.querySelectorAll('#usageDetail .usage-row')].map(row=>row.textContent.replace(/\s+/g,' ').trim()));
 const item=(label,left,state='')=>({state,label,left});
 const named=selector=>page.locator(selector).evaluate(e=>[e.getAttribute('aria-label'),e.title]);
 await open(idle);
 await page.waitForFunction(()=>document.querySelector('#usage .weekly-ring'));await frames();

 assert.deepEqual(await rings(),{shown:true,items:[item('周','50'),item('5H','85')],dot:false,reason:false},'both windows, weekly first, filled with what is left');
 assert.deepEqual(await menuRows(),['5 小时额度 已用 15% 09:05 重置','周额度 已用 50% 12月9日 12:00 重置'],'the menu says what is used');
 const said='本周剩余额度：50%（12月9日 12:00 重置）；5 小时剩余额度：85%（09:05 重置）',tip=said.replace('；','\n');
 assert.deepEqual(await named('#usage'),[said,tip],'the full reading for screen readers and, a line per ring, as the tooltip');
 const box=await page.evaluate(()=>{const r=e=>document.querySelector(e).getBoundingClientRect();return {model:r('#modelButton'),usage:r('#usage')}});
 assert.ok(box.usage.left>=box.model.right&&Math.abs((box.usage.top+box.usage.bottom)/2-(box.model.top+box.model.bottom)/2)<2,'right of the model button, on its line');
 const colour=(selector,variable)=>page.locator(selector).first().evaluate((e,variable)=>{const probe=document.body.appendChild(document.createElement('i'));probe.style.color='var('+variable+')';const c=getComputedStyle(probe).color;probe.remove();return getComputedStyle(e).color===c},variable);
 assert.equal(await colour('#usage .usage-week','--accent'),true,'an ordinary reading in the accent colour');

 // 20% or less left: that ring turns orange, and the model button warns.
 await setUsage(both(win(300,15,today),win(10080,85,later)));
 assert.deepEqual(await rings(),{shown:true,items:[item('周','15','warning'),item('5H','85')],dot:true,reason:false});
 assert.equal(await colour('#usage .usage-week.warning','--warn'),true,'in the warning colour');
 await setUsage(both(win(300,85,today),win(10080,50,later)));
 assert.deepEqual(await rings(),{shown:true,items:[item('周','50'),item('5H','15','warning')],dot:true,reason:false},'the 5-hour one too');

 // A tool without a 5-hour limit (Codex) has the weekly ring alone; the menu says the other has no limit.
 await setUsage(both(undefined,win(10080,10,later)));
 assert.deepEqual(await rings(),{shown:true,items:[item('周','90')],dot:false,reason:false});
 assert.deepEqual(await menuRows(),['5 小时额度 无此限制','周额度 已用 10% 12月9日 12:00 重置']);
 assert.deepEqual(await named('#usage'),['本周剩余额度：90%（12月9日 12:00 重置）','本周剩余额度：90%（12月9日 12:00 重置）']);
 await setUsage(both(win(300,15,today)));
 assert.deepEqual((await rings()).items,[item('5H','85')]);
 // No numbers at all: no rings, and their place says so.
 const none=async()=>({...await rings(),text:await page.locator('#quota').innerText(),name:await page.locator('#quota').getAttribute('aria-label')});
 await setUsage(both(win(300,undefined),win(10080,undefined)));
 assert.deepEqual(await none(),{shown:false,items:[],dot:false,reason:true,text:'暂无额度数据',name:'Claude Code 暂无额度数据'},'no numbers: no rings, a muted reason');

 // Past its reset the window was refilled: full and 待更新 until the next read, as in the menu, and not warning.
 await setUsage(both(win(300,15,today),win(10080,95,past)));
 assert.deepEqual(await rings(),{shown:true,items:[item('周','100'),item('5H','85')],dot:false,reason:false});
 assert.deepEqual(await menuRows(),['5 小时额度 已用 15% 09:05 重置','周额度 待更新']);
 assert.equal(await page.locator('#usage').getAttribute('aria-label'),'本周剩余额度：待更新；5 小时剩余额度：85%（09:05 重置）');

 // agy's extra group is a quota of its own: picked by group, it never takes the place of the tool's windows.
 const extra={limitName:'Claude/GPT',extra:true,primary:win(10080,90,later)};
 await setUsage({rateLimitsByLimitId:{0:extra,1:{limitName:'Gemini',primary:win(300,10,today),secondary:win(10080,40,later)}}});
 assert.deepEqual(await rings(),{shown:true,items:[item('周','60'),item('5H','90')],dot:true,reason:false},'the tool\'s own windows, though the extra group comes first; its 90% warns on the model button');
 assert.deepEqual(await menuRows(),['5 小时额度 已用 10% 09:05 重置','周额度 已用 40% 12月9日 12:00 重置','Claude/GPT 5 小时额度 无此限制','Claude/GPT 周额度 已用 90% 12月9日 12:00 重置']);
 await setUsage({rateLimitsByLimitId:{0:extra,1:{limitName:'Gemini',primary:win(300,10,today)}}});
 assert.deepEqual((await rings()).items,[item('5H','90')],'no weekly window of its own: the extra group\'s does not stand in');
 await setUsage({rateLimitsByLimitId:{0:extra}});
 assert.deepEqual(await none(),{shown:false,items:[],dot:true,reason:true,text:'暂无额度数据',name:'Claude Code 暂无额度数据'},'only the extra group: no rings of the tool\'s own (its 90% still warns on the model button)');

 // Why a read is old follows the reading in the rings' tooltip, and is the menu box's tooltip; the bridge's reason is the
 // menu box's.
 await setUsage({...both(win(300,15,today),win(10080,50,later)),stale:true});
 assert.deepEqual(await page.evaluate(()=>[document.querySelector('#usage').title,document.querySelector('#usageDetail').title]),[tip+'\n额度为上次读取结果，刷新暂未成功','额度为上次读取结果，刷新暂未成功']);
 await setUsage({...both(win(300,15,today),win(10080,50,later)),reason:'Claude 额度每小时读取一次'});
 assert.deepEqual(await page.evaluate(()=>[document.querySelector('#usage').title,document.querySelector('#usageDetail').title]),[tip,'Claude 额度每小时读取一次']);
 await setUsage(both(win(300,15,today),win(10080,50,later)));
 assert.equal(await page.locator('#usage').getAttribute('title'),tip);

 // Tapping the rings opens the model menu with the details.
 await page.click('#usage');
 assert.equal(await page.locator('#modelMenu').isVisible(),true,'tapping them opens the menu');
 assert.equal(await page.locator('#modelButton').getAttribute('aria-expanded'),'true');
 assert.match(await page.locator('#usageDetail').innerText(),/5 小时额度\s+已用 15%\s+09:05 重置/,'the details are in the menu');
 await page.keyboard.press('Escape');await page.locator('#modelMenu').waitFor({state:'hidden'});
 assert.equal(await page.locator('#modelButton').getAttribute('aria-expanded'),'false');

 // Room. A phone's row is compact (14397b3): the model button has a line of its own, its name wrapping rather than cut, and the
 // rings, 停止 and 发送 the line under it. A wider row short of room keeps everything on one line: the rings only go last
 // (fitComposerRow's last step), so nothing overlaps and the model name stays whole while it can.
 // Idle with an empty box, and running with text typed (整理, the stop button and 排队发送 all showing).
 const layout=(p=page)=>p.evaluate(()=>{
  const row=document.querySelector('#composerWrap .compose-actions'),r=row.getBoundingClientRect(),label=document.querySelector('#modelButtonLabel');
  const items=[...row.children].filter(e=>!e.classList.contains('compose-spacer')).map(e=>e.classList.contains('model-picker')?e.querySelector('#modelButton'):e)
   .filter(e=>e.getClientRects().length&&e.getBoundingClientRect().width>0).map(e=>({id:e.id,box:e.getBoundingClientRect()}));
  const overlaps=[];for(const [i,a] of items.entries())for(const b of items.slice(i+1))if(a.box.right>b.box.left+0.5&&b.box.right>a.box.left+0.5&&a.box.bottom>b.box.top+0.5&&b.box.bottom>a.box.top+0.5)overlaps.push(a.id+'/'+b.id);
  return {compact:row.hasAttribute('data-compact'),fit:row.dataset.fit||'',inside:items.every(({box})=>box.left>=r.left-0.5&&box.right<=r.right+0.5),overlaps,labelCut:label.scrollWidth>label.clientWidth+1,page:document.documentElement.scrollWidth};
 });
 const state=async(width,running)=>{
  await page.setViewportSize({width,height:800});await open(running?busy:idle);await page.fill('#reply',running?'再加一个测试':'');await frames();await frames();
  if(running)assert.deepEqual(await page.evaluate(()=>[document.querySelector('#send').textContent,!document.querySelector('#stop').classList.contains('hidden')]),['排队发送',true]);
  return {...await layout(),rings:(await rings()).items.map(i=>i.label)};
 };
 const all=['周','5H'],fits=(width,compact,fit='',rings=all)=>({compact,fit,inside:true,overlaps:[],labelCut:false,page:width,rings});
 assert.deepEqual(await state(1280,false),fits(1280,false),'1280: one line, whole');
 assert.deepEqual(await state(1280,true),fits(1280,false),'1280 running with text: whole');
 assert.deepEqual(await state(900,false),fits(900,false),'900: one line, whole');
 assert.deepEqual(await state(900,true),fits(900,false),'900 running with text: whole');
 for(const width of [390,360,320])assert.deepEqual(await state(width,false),fits(width,true),width+': the compact row, rings under the model');
 for(const width of [390,320])assert.deepEqual(await state(width,true),fits(width,true),width+' running with text: the compact row');
 // A longer model name: on a phone it wraps on its own line and the rings stay; on a wider row the rest gives way first,
 // then the rings, and a name too long to be whole even without them is cut either way, so the rings stay.
 const renamed=async name=>{await page.evaluate(name=>{document.querySelector('#modelButtonLabel').textContent=name},name);await frames();await frames();const {compact,fit,labelCut,overlaps,inside}=await layout();return {compact,fit,labelCut,overlaps,inside,rings:(await rings()).items.map(i=>i.label)}};
 const seen=(compact,fit,labelCut,rings=all)=>({compact,fit,labelCut,overlaps:[],inside:true,rings});
 await state(320,true);
 assert.deepEqual(await renamed('Opus 5.5 · 1M context · extended thinking'),seen(true,'',false),'320: a long name wraps on its own line, the rings stay');
 await state(900,true);
 assert.deepEqual(await renamed('Opus 5.5 · 1M context'),seen(false,'labels tool',false),'900: a longer name takes 整理\'s label first');
 assert.deepEqual(await renamed('Opus 5.5 · 1M context · extended'),seen(false,'labels tool values caret tight',false),'then the caret and the spare padding; the rings stay');
 assert.deepEqual(await renamed('Opus 5.5 · 1M context · extended t'),seen(false,'labels tool values caret tight snug stack quota',false,[]),'a little longer: only then the rings go');
 assert.deepEqual(await renamed('Opus 5.5 · 1M context · extended thinking'),seen(false,'labels tool values caret tight snug stack',true),'too long to be whole even without them: cut either way, so the rings stay');
 assert.deepEqual(await renamed('Opus 5.5'),seen(false,'',false),'and returns it');

 // Opened straight at 320: the composer appears after the quota is read, and the row still fits itself.
 const narrow=await start({width:320,height:640});
 await narrow.page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},idle);
 await narrow.page.waitForFunction(()=>document.querySelector('#usage .weekly-ring'));await frames(narrow.page);
 assert.deepEqual(await layout(narrow.page),{compact:true,fit:'',inside:true,overlaps:[],labelCut:false,page:320},'opened at 320: the compact row, model name whole');
 await narrow.context.close();

 // KNOWN BUG (found 2026-12-09, not fixed here): a failed read after a good one should keep the rings and say so in the menu
 // only (showUsageFailure). It decides "no reading yet" by #quota having no ring of its own, which since c02a7db it never has
 // while the admin's rings show, so 额度读取失败 with its hollow ring appears beside the still-shown 周/5H rings until the next
 // good read.
 await page.setViewportSize({width:1280,height:900});await open(idle);await setUsage(both(win(300,15,today),win(10080,50,later)));
 usageFails=true;await page.evaluate(()=>loadUsage(true));await page.waitForFunction(()=>!usageBusy);await frames();
 assert.equal(await page.locator('#usageDetail .usage-note').textContent(),'（未能刷新）额度暂时无法读取：boom','a later failure is said in the menu');
 assert.deepEqual(await rings(),{shown:true,items:[item('周','50'),item('5H','85')],dot:false,reason:false},'a later failure keeps the rings and adds no 额度读取失败 beside them');
 usageFails=false;

 assert.deepEqual(errors,[]);
 console.log('PASS: the admin\'s 周/5H rings next to the model in the CLI workspace: what is left of the tool\'s own windows, warning, full reading, open the menu with the used values (待更新, 无此限制), a reason without numbers; the compact row on phones and the rings going last on a tight wide row');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
