const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace): an approval card offers 允许 / 拒绝 only while its request is pending.
// A: answered on another device while the session is open: the list disables the buttons, the next history read removes
//    the card. B: answered here: the card keeps its answer on screen, but leaving and reopening the session does not bring
//    the request back. C: a late answer (409) replaces the card with a short note. D: a stale copy reopened after the
//    request ended elsewhere shows no live buttons, and the history read removes it.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const waiting='11111111-1111-1111-1111-111111111111',other='22222222-2222-2222-2222-222222222222';
 const thread=(id,title,extra={})=>({id,title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300,...extra});
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}];
 // listed: the list's approvals_pending; request: the pending request the history lists (null when none); after: what the turn did since.
 let listed=1,request='req-1',after=[],approvalReply=null,holdHistory=null;
 const card=id=>({id,kind:'command',title:'运行命令',detail:'rm -rf build',status:'pending'});
 const listing=()=>({provider:'multi',device:'217',providers,projects:[{id:'claude-wa',name:'work-anywhere',provider:'claude',root:'/home/u/wa',threads:[
  thread(waiting,'等批准的会话',{status:{type:'active'},runtime_phase:'running',permission:'ask',...(listed?{approvals_pending:listed,approval_at:1000}:{})}),thread(other,'另一个会话',{updated_at:200})]}]});
 const history=id=>id===other?[{id:'o1',role:'assistant',text:'别的会话'}]:
  [{id:'u1',role:'user',text:'重新构建'},...after,...(request?[{id:'approval:'+request,role:'approval',text:'运行命令',approval:card(request)}]:[])];
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const request_=route.request(),path=new URL(request_.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing()});
  if(request_.method()==='POST'){
   posts.push({path,body:JSON.parse(request_.postData()||'null')});
   if(path.includes('/approvals/')){
    if(approvalReply)return route.fulfill(approvalReply);
    listed=0;request=null;after=[...after,{id:'c-'+posts.length,role:'command',text:'$ npm run build'}];
    return route.fulfill({json:{approval:{...card(path.split('/').pop()),status:'allowed'}}});
   }
   return route.fulfill({json:{}});
  }
  if(path.startsWith('/api/codex/threads/')){const id=path.split('/')[4];if(id===waiting&&holdHistory)await holdHistory;return route.fulfill({json:{messages:history(id),next_cursor:null}})}
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const sleep=ms=>new Promise(r=>setTimeout(r,ms));
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const cards=()=>page.evaluate(()=>[...document.querySelectorAll('.approval-card')].map(c=>({id:c.closest('[data-message-id]').dataset.messageId,answered:c.classList.contains('answered'),
  live:[...c.querySelectorAll('button')].filter(b=>!b.disabled&&b.offsetParent!==null).map(b=>b.textContent),feedback:c.querySelector('.approval-feedback')?.textContent||''})));
 const cachedApprovals=()=>page.evaluate(id=>(threadCache.get(id)?.messages||[]).filter(m=>m.role==='approval').map(m=>m.id),waiting);
 const sync=async()=>{await page.evaluate(()=>queueSync({history:true,projects:true}));await sleep(400);await frames()};
 const live=['允许','本会话都允许','拒绝'];

 // A: answered on another device while the session is on screen.
 await open(waiting);await page.waitForSelector('.approval-card');
 assert.deepEqual(await cards(),[{id:'approval:req-1',answered:false,live,feedback:''}]);
 listed=0;// the list already says nothing is pending; the history read has not come yet
 holdHistory=new Promise(()=>{});await page.evaluate(()=>loadProjects(true));await frames();
 assert.deepEqual((await cards()).map(c=>c.live),[[]],'no live buttons once the list says nothing is pending');
 holdHistory=null;request=null;after=[{id:'c1',role:'command',text:'$ npm run build'}];
 await page.reload();await page.waitForFunction(()=>projects.length>0);// drop the held read
 await open(waiting);await page.waitForSelector('[data-message-id="c1"]',{state:'attached'});await frames();
 assert.deepEqual(await cards(),[],'the history read removes a request answered elsewhere');
 assert.deepEqual(await cachedApprovals(),[]);

 // The same with the session open throughout: list and history move together.
 listed=1;request='req-2';await sync();
 assert.deepEqual(await cards(),[{id:'approval:req-2',answered:false,live,feedback:''}]);
 listed=0;request=null;after=[...after,{id:'c2',role:'command',text:'$ ls'}];await sync();
 assert.deepEqual(await cards(),[],'answered elsewhere: the card goes');
 assert.deepEqual(await cachedApprovals(),[]);

 // B: answered here; the turn goes on, and the session is left and reopened.
 listed=1;request='req-3';await sync();
 await page.click('.approval-card button[data-decision="allow"]');
 await page.waitForFunction(()=>document.querySelector('.approval-card .approval-feedback')?.textContent==='已允许');
 await sync();
 assert.deepEqual(await cards(),[{id:'approval:req-3',answered:true,live:[],feedback:'已允许'}],'the answer stays on screen');
 assert.deepEqual(await cachedApprovals(),[],'but the answered request leaves the cached copy');
 await open(other);await page.waitForSelector('[data-message-id="o1"]');
 await open(waiting);await page.waitForSelector('[data-message-id="u1"]');await sleep(400);await frames();
 assert.deepEqual(await cards(),[],'reopening does not bring the answered request back');

 // C: an answer that comes too late (409) removes the card and says so briefly.
 listed=1;request='req-4';await sync();
 approvalReply={status:409,json:{error:'Bridge returned HTTP 409'}};
 await page.click('.approval-card button[data-decision="deny"]');
 await page.waitForFunction(()=>!document.querySelector('.approval-card'));
 assert.equal(await page.locator('[data-message-id="approval:req-4"]').innerText(),'状态\n这个请求已经处理过，或者这一轮已经结束');
 assert.equal(await page.locator('#messages').innerText().then(t=>t.includes('失败')||t.includes('HTTP 409')),false,'no error text');
 assert.deepEqual(await cachedApprovals(),[]);
 approvalReply=null;listed=0;request=null;await sync();

 // D: a copy saved while a request was pending, reopened after it ended elsewhere (same activity time, so the copy is fresh).
 listed=1;request='req-5';await sync();await page.waitForSelector('[data-message-id="approval:req-5"] .approval-card');
 await open(other);await page.waitForSelector('[data-message-id="o1"]');
 listed=0;request=null;await page.evaluate(()=>loadProjects(true));await frames();
 let release;holdHistory=new Promise(resolve=>{release=resolve});
 await open(waiting);await page.waitForSelector('[data-message-id="approval:req-5"] .approval-card');
 assert.deepEqual((await cards()).map(c=>c.live),[[]],'the stale copy offers no buttons');
 holdHistory=null;release();await sleep(400);await frames();
 assert.deepEqual(await cards(),[],'and the history read removes it');

 assert.deepEqual(errors,[]);
 console.log('PASS: approval cards stop offering answers once nothing is pending, answered requests do not come back on reopen, a late answer leaves a short note');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
