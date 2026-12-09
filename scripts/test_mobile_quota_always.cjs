const fs=require('fs'),path=require('path'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// The CLI workspace's quota next to the model is never blank: it shows the current machine's and the current tool's
// weekly and 5-hour rings (the admin's 周/5H in #usage since c02a7db, filled with what is left), and with no number the CLI's
// #quota: a hollow ring and why — 读取中 (before the machine's first answer, or
// while the computer is still reading that tool), Gemini 未登录, 额度读取失败, 暂无额度数据 — still a button that opens the
// model menu, the whole reason as its name. Each machine's last answer comes back at once when the machine is shown again
// (217, 218 and the relayed 217/130), a failure on one machine is not shown on another, and sessions of another tool, the
// top bar's tools and the new-task dialog always leave the quota of the session on screen. A narrow phone keeps the
// rings while a turn runs (test_mobile_quota_chip.cjs has every step). With QUOTA_SHOTS=<dir> each state is photographed.
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const machines=[{id:'217',label:'217'},{id:'218',label:'218'},{id:'217/130',label:'130'}];
const base={'217':1,'218':10,'217/130':20};
const thread=(n,title,provider,model,extra={})=>({id:id(n),title,provider,model,status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:100+n,...extra});
// 130 is signed out of Gemini, as the real one was on 2026-12-08: its tool button says 待登录, its quota 未登录.
const listing=m=>{const b=base[m];return {provider:'multi',device:m,machines,machine:m,
 providers:[{id:'claude',ready:true},{id:'codex',ready:true},m==='217/130'?{id:'gemini',ready:false,status:'signed_out'}:{id:'gemini',ready:true}],
 projects:[
  {id:'c'+b,name:'claude-proj',provider:'claude',threads:[thread(b,'Claude on '+m,'claude','opus'),thread(b+1,'Running on '+m,'claude','opus',{status:{type:'active'},runtime_phase:'running'})]},
  {id:'x'+b,name:'codex-proj',provider:'codex',threads:[thread(b+2,'Codex on '+m,'codex','gpt-6.2-astra')]},
  {id:'g'+b,name:'gemini-proj',provider:'gemini',threads:[thread(b+3,'Gemini on '+m,'gemini','gemini-4-neon-high')]}]}};
const models=[{id:'opus',name:'Opus 5.5',provider:'claude'},{id:'gpt-6.2-astra',name:'GPT-6.2-Astra',provider:'codex'},{id:'gemini-4-neon-high',name:'Gemini 4 Neon (High)',provider:'gemini'}];
const at=iso=>Date.parse(iso)/1000,today=at('2026-12-05T09:05:00+08:00'),later=at('2026-12-09T12:00:00+08:00');
const pair=(name,session,weekly)=>({rateLimitsByLimitId:{0:{limitName:name,primary:{windowDurationMins:300,usedPercent:session,resetsAt:today},secondary:{windowDurationMins:10080,usedPercent:weekly,resetsAt:later}}}});
const weeklyOnly=weekly=>({rateLimitsByLimitId:{0:{primary:{windowDurationMins:10080,usedPercent:weekly,resetsAt:later}}}});
const signedOut={stale:true,signedOut:true,error:'Gemini 未登录，请在设备上运行 agy 登录',reason:'Error: Please sign in to view account usage.',rateLimitsByLimitId:{}};
const fresh=()=>({
 '217':{usageByProvider:{claude:pair('Claude',11,21),codex:weeklyOnly(31),gemini:pair('Gemini',41,51)}},
 '218':{usageByProvider:{claude:pair('Claude',12,85),codex:weeklyOnly(32),gemini:pair('Gemini',42,52)}},
 '217/130':{usageByProvider:{claude:pair('Claude',13,23),codex:weeklyOnly(33),gemini:signedOut}},
});
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 const shots=process.env.QUOTA_SHOTS;if(shots)fs.mkdirSync(shots,{recursive:true});
 try{
 for(const width of [390,1280]){
  const errors=[],held=new Map(),failing=new Set();let usage=fresh(),usageReads=0;
  const page=await browser.newPage({viewport:{width,height:width>800?900:780},timezoneId:'Asia/Singapore'});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.clock.setFixedTime(new Date('2026-12-05T08:00:00+08:00'));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};
   if(!sessionStorage.getItem('seeded')){sessionStorage.setItem('seeded','1');localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-running-send','queued')}});
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),where=url.pathname,m=url.searchParams.get('machine')||'217';
   if(where==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(where==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(where==='/api/codex/projects')return route.fulfill({json:listing(m)}).catch(()=>{});
   if(where==='/api/codex/usage'){
    usageReads++;if(held.has(m))await held.get(m).promise;
    return route.fulfill(failing.has(m)?{status:503,json:{error:'本机 Codex 未连接'}}:{json:usage[m]}).catch(()=>{});
   }
   if(where==='/api/codex/models')return route.fulfill({json:{models}});
   if(where.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  // A machine's usage read waits until released, to see what shows meanwhile.
  const hold=m=>{let release;const promise=new Promise(r=>{release=r});held.set(m,{promise,release})};
  const release=async m=>{held.get(m).release();held.delete(m);await page.waitForFunction(()=>!usageBusy);await frames()};
  const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
  const tap=selector=>page.evaluate(selector=>document.querySelector(selector).click(),selector);
  const open=async n=>{await page.evaluate(n=>{const found=findThread(n);return openThread(found.project,found.thread)},id(n));await frames()};
  const switchTo=async m=>{await tap('#machineSwitch button[data-machine="'+m+'"]');await page.waitForFunction(m=>currentMachine===m&&projects.length>0&&!projectBusy,m);await frames()};
  // What the composer shows: the reason in #quota when it is on screen (null when not), the rings with their label and what
  // is left, the accessible name of what is on screen (#quota's, else the rings'), the model button's dot.
  const quota=()=>page.evaluate(()=>{const q=document.querySelector('#quota'),u=document.querySelector('#usage');
   const visible=e=>{const r=e.getBoundingClientRect();return getComputedStyle(e).display!=='none'&&r.width>0&&r.height>0};
   return {reason:visible(q)?[...q.querySelectorAll('.quota-reason')].map(e=>e.textContent).join(' '):null,
    rings:visible(u)?[...u.querySelectorAll('.weekly-ring')].map(r=>r.innerText.trim()+' '+r.getAttribute('aria-valuenow')):[],
    name:visible(q)?q.getAttribute('aria-label'):visible(u)?u.getAttribute('aria-label'):null,dot:document.querySelector('#modelButton').classList.contains('quota-warning')}});
  // s and w are the percentages used; the rings show what is left.
  const reading=(s,w,dot=false)=>({reason:null,rings:s===null?['周 '+(100-w)]:['周 '+(100-w),'5H '+(100-s)],name:s===null?codexSaid(w):said(s,w),dot});
  const none=(text,name)=>({reason:text,rings:[],name,dot:false});
  const said=(s,w)=>'本周剩余额度：'+(100-w)+'%（12月9日 12:00 重置）；5 小时剩余额度：'+(100-s)+'%（09:05 重置）';
  const codexSaid=w=>'本周剩余额度：'+(100-w)+'%（12月9日 12:00 重置）';
  const shot=async name=>{if(!shots)return;await frames();await page.screenshot({path:path.join(shots,name+'-'+width+'.png')});
   const box=await page.locator('#composerWrap .composer').boundingBox();if(box)await page.screenshot({path:path.join(shots,name+'-'+width+'-composer.png'),clip:{x:Math.max(0,box.x-4),y:Math.max(0,box.y-4),width:Math.min(width,box.width+8),height:box.height+8}})};
  const where=` at ${width}px`;

  // (b) Before the machine's first answer: 读取中, not an empty space.
  hold('217');
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  await open(1);
  assert.deepEqual(await quota(),none('读取中','额度读取中'),'before the first answer'+where);
  await shot('reading');
  // (a) The read fails: 额度读取失败, and the reason in the tooltip.
  failing.add('217');await release('217');
  assert.deepEqual(await quota(),none('额度读取失败','额度读取失败，打开模型菜单重新读取'),'a failed first read'+where);
  assert.equal(await page.locator('#quota').getAttribute('title'),'额度暂时无法读取：本机 Codex 未连接');
  await shot('read-failed');
  failing.delete('217');

  // (b, a real bug) Another machine is not shown the first one's failure: 218 says 读取中 until its own answer comes.
  hold('218');await switchTo('218');await open(10);
  assert.deepEqual(await quota(),none('读取中','额度读取中'),'218 right after the switch, 217\'s failure left behind'+where);
  await release('218');
  assert.deepEqual(await quota(),reading(12,85,true),'then 218\'s own numbers, its 85% weekly warning on the model button'+where);
  // (c) Back on 217: its last word (the failure) at once, then its numbers.
  hold('217');await switchTo('217');await open(1);
  assert.deepEqual(await quota(),none('额度读取失败','额度读取失败，打开模型菜单重新读取'),'217 again: its own last answer, not 218\'s numbers or its warning'+where);
  await release('217');
  assert.deepEqual(await quota(),reading(11,21),'and its numbers once read'+where);
  await shot('claude');

  // (c) Sessions of other tools show their own tool's quota.
  await open(3);assert.deepEqual(await quota(),reading(null,31),'a Codex session'+where);
  await shot('codex');
  await open(4);assert.deepEqual(await quota(),reading(41,51),'a Gemini session'+where);
  await open(1);assert.deepEqual(await quota(),reading(11,21),'a Claude session'+where);
  // (c) The top bar's tools, then a session of that tool.
  await tap('#providerSwitch button[data-provider="codex"]');await open(3);
  assert.deepEqual(await quota(),reading(null,31),'Codex picked in the top bar'+where);
  await tap('#providerSwitch button[data-provider="claude"]');await open(1);
  assert.deepEqual(await quota(),reading(11,21),'and Claude again'+where);
  // (c) The new-task dialog with another tool picked, closed again: the session's quota stays.
  await tap('#newButton');await page.waitForSelector('#newDialog[open]');await tap('#newTool button[data-provider="gemini"]');
  await page.keyboard.press('Escape');await page.waitForFunction(()=>!document.querySelector('#newDialog').open);await frames();
  assert.deepEqual(await quota(),reading(11,21),'after the new-task dialog'+where);

  // (c) A machine shown before comes back with its numbers at once, while it is read again.
  const reads=usageReads;hold('218');await switchTo('218');await open(10);
  assert.deepEqual(await quota(),reading(12,85,true),'218 again: its numbers at once'+where);
  assert.equal(usageReads,reads+1,'and read again');await release('218');
  // (c) The relayed device: its own quota, after 读取中 and without 218's warning.
  hold('217/130');await switchTo('217/130');await open(20);
  assert.deepEqual(await quota(),none('读取中','额度读取中'),'the relayed 130 before its first answer'+where);
  await release('217/130');
  assert.deepEqual(await quota(),reading(13,23),'the relayed 130\'s Claude quota'+where);
  // (a) Gemini signed out: 未登录, the whole message as the name; still a button that opens the menu with the line.
  await open(23);
  assert.deepEqual(await quota(),none('Gemini 未登录','Gemini 未登录，请在设备上运行 agy 登录'),'Gemini signed out'+where);
  assert.equal(await page.locator('#quota').getAttribute('title'),'Gemini 未登录，请在设备上运行 agy 登录\nError: Please sign in to view account usage.');
  await shot('signed-out');
  await page.click('#quota');
  assert.equal(await page.locator('#modelMenu').isVisible(),true,'tapping it opens the model menu'+where);
  assert.equal(await page.locator('#quota').getAttribute('aria-expanded'),'true');
  assert.equal(await page.locator('#usageDetail .usage-note').textContent(),'Gemini 未登录，请在设备上运行 agy 登录','the menu says it in a line');
  await page.keyboard.press('Escape');await page.locator('#modelMenu').waitFor({state:'hidden'});await page.waitForFunction(()=>!usageBusy);
  // (a) A tool missing from the answer: 暂无额度数据.
  const {codex,...withoutCodex}=usage['217/130'].usageByProvider;usage['217/130']={usageByProvider:withoutCodex};
  await page.evaluate(()=>loadUsage(true));await open(22);
  assert.deepEqual(await quota(),none('暂无额度数据','Codex 暂无额度数据'),'a tool the answer leaves out'+where);
  await shot('no-data');
  // (a) A tool whose read failed on the computer, with no number kept: 额度读取失败 with its reason.
  usage['217/130']={usageByProvider:{...withoutCodex,codex:{rateLimitsByLimitId:{},stale:true,error:'Codex 额度刷新失败，请检查设备登录状态'}}};
  await page.evaluate(()=>loadUsage(true));await frames();
  assert.deepEqual(await quota(),none('额度读取失败','额度读取失败：Codex 额度刷新失败，请检查设备登录状态'),'a failed read on the computer'+where);
  // (b) A computer that just started is still reading a tool: 读取中, and the page asks again soon by itself.
  usage['217/130']={usageByProvider:{...withoutCodex,codex:{rateLimitsByLimitId:{},error:'Codex 额度正在读取'}}};
  await page.evaluate(()=>loadUsage(true));await frames();
  assert.deepEqual(await quota(),none('读取中','Codex 额度正在读取'),'still being read on the computer'+where);
  assert.equal(await page.evaluate(()=>usageRetry!==0),true,'a read again is due');
  usage['217/130']={usageByProvider:{...withoutCodex,codex:weeklyOnly(33)}};
  await page.evaluate(()=>loadUsage(true));await frames();
  assert.deepEqual([await quota(),await page.evaluate(()=>usageRetry)],[reading(null,33),0],'once read, no more asking'+where);
  usage=fresh();

  // (d) A narrow phone while a turn runs with text in the box keeps the rings; a reason without numbers keeps its hollow ring.
  if(width===390){
   await switchTo('217');
   // The phone's compact row (14397b3) puts the rings under the model's own line.
   const narrow=async(w,n,text)=>{await page.setViewportSize({width:w,height:780});await open(n);await page.fill('#reply',text);await frames();await frames();
    return page.evaluate(()=>{const q=document.querySelector('#quota'),label=document.querySelector('#modelButtonLabel');
     return {compact:document.querySelector('#composerWrap .compose-actions').hasAttribute('data-compact'),rings:[...document.querySelectorAll('#usage .weekly-ring')].filter(r=>r.getBoundingClientRect().width>0).length,
      reason:q.getBoundingClientRect().width>0,cut:label.scrollWidth>label.clientWidth+1,page:document.documentElement.scrollWidth}})};
   for(const w of [390,375,360,340,320]){
    const seen=await narrow(w,2,'再加一个测试');
    assert.deepEqual([seen.rings,seen.reason,seen.cut,seen.page],[2,false,false,w],`${w}px running with text (Opus 5.5): the rings stay, the name whole (compact: ${seen.compact})`);
   }
   await shot('narrow-running');
   await page.setViewportSize({width:320,height:780});
   usage['217']={usageByProvider:{...usage['217'].usageByProvider,claude:{rateLimitsByLimitId:{},error:'Claude 额度正在读取'}}};
   await page.evaluate(()=>loadUsage(true));await page.waitForFunction(()=>!usageBusy);await open(2);await page.fill('#reply','再加一个测试');await frames();await frames();
   assert.deepEqual(await page.evaluate(()=>[document.querySelectorAll('#quota .quota-ring').length,document.querySelector('#quota').getBoundingClientRect().width>0,document.querySelector('#quota').getAttribute('aria-label')]),[1,true,'Claude 额度正在读取'],'320px running: 读取中 keeps its hollow ring, the reason in its name');
   await shot('narrow-reading');
   usage=fresh();await page.evaluate(()=>loadUsage(true));await page.waitForFunction(()=>!usageBusy);await page.setViewportSize({width,height:780});
  }
  assert.deepEqual(errors,[]);
  await page.close();
 }
 console.log('PASS: the quota next to the model is never blank (读取中, Gemini 未登录, 额度读取失败, 暂无额度数据, a button with the whole reason) and follows the machine (217, 218, relayed 130: its own last answer at once, no other machine\'s failure) and the tool (sessions, top bar, new-task dialog); the rings stay on a narrow phone while a turn runs; 390 and 1280');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
