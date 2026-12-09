const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace): a session that starts or stops waiting for approval is noticed by a background list
// refresh. 等你批准 in the list, the news count and the 最近 popup follow approvals_pending, and a newer request
// (approval_at) redraws the list even when the count stays the same.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[];
 const running='11111111-1111-1111-1111-111111111111',other='22222222-2222-2222-2222-222222222222';
 const thread=(id,title,extra={})=>({id,title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300,...extra});
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}];
 let pending=0,approvalAt=0;
 const listing=()=>({provider:'multi',device:'217',providers,projects:[{id:'claude-wa',name:'work-anywhere',provider:'claude',root:'/home/u/wa',threads:[
  thread(running,'跑着的会话',{status:{type:'active'},runtime_phase:'running',permission:'ask',...(pending?{approvals_pending:pending,approval_at:approvalAt}:{})}),thread(other,'另一个会话',{updated_at:200})]}]});
 const page=await browser.newPage({viewport:{width:390,height:844}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing()});
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const refresh=async()=>{await page.evaluate(()=>loadProjects(true));await frames()};
 const state=()=>page.evaluate(id=>({label:document.querySelector(`#runningTasks .thread[data-thread-id="${id}"] .task-label`)?.textContent,
  count:document.querySelector('#notificationCount').classList.contains('hidden')?'':document.querySelector('#notificationCount').textContent,
  popup:[...document.querySelectorAll('#activityItems .completion-unread')].map(n=>n.textContent)}),running);

 assert.deepEqual(await state(),{label:'运行中',count:'',popup:[]});
 // The turn asks for approval: a background refresh (no foreground reload) shows it.
 pending=1;approvalAt=1000;await refresh();
 assert.deepEqual(await state(),{label:'等你批准',count:'1',popup:[]},'a background refresh shows 等你批准 and counts it');
 // Answered on another device: the next background refresh drops it again.
 pending=0;await refresh();
 assert.deepEqual(await state(),{label:'运行中',count:'',popup:[]},'an answer elsewhere clears 等你批准 and the count');

 // The 最近 popup, left open, follows too.
 await page.evaluate(()=>showActivityPopup());await frames();
 assert.deepEqual((await state()).popup,['运行中']);
 pending=1;approvalAt=2000;await refresh();
 assert.deepEqual((await state()).popup,['等你批准'],'the open popup shows the new request');
 pending=0;await refresh();
 assert.deepEqual((await state()).popup,['运行中'],'and drops it once answered');
 await page.evaluate(()=>document.querySelector('#activityDialog').close());

 // One request answered and the next one asked between two reads: same count, newer approval_at, the list is redrawn.
 pending=1;approvalAt=3000;await refresh();
 await page.evaluate(()=>{window.__sidebarDraws=0;const draw=renderSidebar;window.renderSidebar=function(){window.__sidebarDraws++;return draw.apply(this,arguments)}});
 approvalAt=4000;await refresh();
 assert.equal(await page.evaluate(()=>window.__sidebarDraws),1,'a newer request redraws the list');
 await refresh();
 assert.equal(await page.evaluate(()=>window.__sidebarDraws),1,'an unchanged list is not redrawn');

 assert.deepEqual(errors,[]);
 console.log('PASS: background refreshes follow approvals_pending / approval_at in the list, the news count and the open 最近 popup');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
