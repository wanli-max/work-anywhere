const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// 权限 (CLI workspaces): the model menu offers 完全放权 / 自动审核 / 自动接受改文件 / 每步需批准, per session and remembered as
// the default for new ones; sends carry it. Gemini cannot ask, so it stays on 完全放权. A turn waiting for approval is
// labelled 等你批准 in the list and shows a card with 允许 / 本会话都允许 / 拒绝 that answers the computer.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const waiting='11111111-1111-1111-1111-111111111111',idle='22222222-2222-2222-2222-222222222222',gemini='33333333-3333-3333-3333-333333333333';
 const thread=(id,title,extra={})=>({id,title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300,...extra});
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}];
 const cli=()=>({provider:'multi',device:'217',providers,projects:[
  {id:'claude-wa',name:'work-anywhere',provider:'claude',root:'/home/u/wa',threads:[
   thread(waiting,'等批准的会话',{status:{type:'active'},runtime_phase:'running',approvals_pending:approvalsLeft,permission:'ask'}),thread(idle,'普通会话')]},
  {id:'gemini-notes',name:'notes',provider:'gemini',root:'/home/u/notes',threads:[thread(gemini,'Gemini 会话',{provider:'gemini'})]}]});
 const windows={provider:'codex',device:'Windows',projects:[{id:'p1',name:'work',threads:[{...thread(idle,'桌面会话'),provider:'codex'}]}]};
 let listing=cli,approvalsLeft=1,approvalReply=null;
 const card={id:'req-1',kind:'command',title:'运行命令',detail:'rm -rf build && npm run build',note:'清理后重新构建',path:'',status:'pending'};
 const history=()=>({[waiting]:[{id:'u1',role:'user',text:'重新构建'},...(approvalsLeft?[{id:'approval:req-1',role:'approval',text:'运行命令',approval:card}]:[{id:'c1',role:'command',phase:'command',text:'$ npm run build'}])],
  [idle]:[{id:'a1',role:'assistant',text:'上一轮的回复'}],[gemini]:[{id:'g1',role:'assistant',text:'Gemini 的回复'}]});
 const openPage=async(width=1280)=>{
  const page=await browser.newPage({viewport:{width,height:900}});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-send-mode','fast')});
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:typeof listing==='function'?listing():listing});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'},{id:'default',name:'默认',provider:'gemini'},{id:'default',name:'默认',provider:'codex'}]}});
   if(request.method()==='POST'){
    const body=JSON.parse(request.postData()||'null');posts.push({path,body});
    if(path.includes('/approvals/')){
     if(approvalReply)return route.fulfill(approvalReply);
     approvalsLeft=0;return route.fulfill({json:{approval:{...card,status:'allowed'}}});
    }
    return route.fulfill({status:202,json:{job_id:String(posts.length).padStart(32,'0'),thread_id:path.split('/')[4],status:'waiting'}});
   }
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:history()[path.split('/')[4]]||[],next_cursor:null}});
   if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'running'}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  return page;
 };
 const open=(page,id)=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const frames=page=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const menu=async page=>{await page.click('#modelButton');await page.waitForSelector('#permissionOptions [data-permission]');
  return page.locator('#permissionOptions [role="menuitemradio"]').evaluateAll(items=>items.map(i=>[i.dataset.permission,i.querySelector('.permission-name').textContent,i.getAttribute('aria-checked'),i.disabled]))};

 let page=await openPage();
 // The list: the waiting session says so and counts as news.
 assert.equal(await page.locator(`#runningTasks .thread[data-thread-id="${waiting}"] .task-label`).innerText(),'等你批准');
 assert.equal(await page.locator('#notificationCount').innerText(),'1');

 // 权限 in the model menu, per session: a new session's default is 完全放权 until one is picked.
 await open(page,idle);await page.waitForSelector('[data-message-id="a1"]');
 assert.deepEqual(await menu(page),[['full','完全放权','true',false],['auto','自动审核','false',false],['edits','自动接受改文件','false',false],['ask','每步需批准','false',false]]);
 assert.equal(await page.locator('#permissionIcon').isVisible(),false,'no mark on the model for full access');
 await page.click('#permissionOptions [data-permission="edits"]');
 assert.equal(await page.locator('#modelMenu').isVisible(),false,'a pick closes the menu');
 assert.equal(await page.locator('#permissionIcon').isVisible(),true,'a mark on the model below full access');
 assert.equal(await page.locator('#permissionIcon').getAttribute('aria-label'),'权限：自动接受改文件');
 await page.fill('#reply','改一下 README');await page.press('#reply','Enter');
 await page.waitForFunction(()=>true);for(let i=0;i<50&&!posts.length;i++)await new Promise(r=>setTimeout(r,20));
 assert.deepEqual([posts[0].path,posts[0].body.permission],[`/api/codex/threads/${idle}/turns`,'edits'],'the send carries the mode');
 // The waiting session ran with 每步需批准: its own mode wins over the last pick.
 await open(page,waiting);await page.waitForSelector('.approval-card');
 assert.equal((await menu(page)).find(item=>item[2]==='true')[0],'ask');await page.keyboard.press('Escape');

 // The card says what the turn wants to do.
 assert.deepEqual(await page.locator('.approval-card').evaluate(c=>({title:c.querySelector('.approval-title').textContent,detail:c.querySelector('.approval-detail').textContent,note:c.querySelector('.approval-note').textContent,
  buttons:[...c.querySelectorAll('button')].map(b=>b.textContent)})),
  {title:'Claude Code 想运行命令',detail:'rm -rf build && npm run build',note:'清理后重新构建',buttons:['允许','本会话都允许','拒绝']});
 assert.equal(await page.locator('#threadActivity').innerText(),'等你批准');
 await page.screenshot({path:'/tmp/wa-approval-1280.png'});
 // An answer that comes too late says so: the card gives way to a short note.
 approvalReply={status:409,json:{error:'这个请求已经处理过，或者这一轮已经结束'}};
 await page.click('.approval-card button[data-decision="deny"]');
 await page.waitForFunction(()=>!document.querySelector('.approval-card')&&document.querySelector('[data-message-id="approval:req-1"]').textContent.includes('已经处理过'));
 approvalReply=null;
 assert.deepEqual(posts.at(-1),{path:`/api/codex/threads/${waiting}/approvals/req-1`,body:{decision:'deny'}});
 await page.close();

 // On a phone: 本会话都允许 answers, the card says so, and the list stops waiting.
 page=await openPage(390);approvalsLeft=1;
 await open(page,waiting);await page.waitForSelector('.approval-card');
 assert.equal(await page.locator('.approval-card').evaluate(c=>c.scrollWidth<=c.clientWidth+1),true,'fits at 390');
 await page.screenshot({path:'/tmp/wa-approval-390.png'});
 await page.click('.approval-card button[data-decision="allow_session"]');
 await page.waitForFunction(()=>document.querySelector('.approval-feedback').textContent.startsWith('已允许'));
 assert.deepEqual(posts.at(-1).body,{decision:'allow_session'});
 assert.equal(await page.locator('.approval-card button').first().isVisible(),false,'buttons go once answered');
 await page.waitForFunction(()=>!projects.some(p=>p.threads.some(t=>t.approvals_pending)));
 await page.close();

 // Gemini cannot ask: only 完全放权, and its sends say full.
 page=await openPage();
 await page.evaluate(()=>{localStorage.setItem('workanywhere-permissions',JSON.stringify({default:'ask'}))});
 await page.reload();await page.waitForFunction(()=>projects.length>0);
 await page.locator('#providerSwitch button[data-provider="gemini"]').click();
 await open(page,gemini);await page.waitForSelector('[data-message-id="g1"]');
 const items=await menu(page);
 assert.deepEqual(items.map(i=>[i[0],i[2],i[3]]),[['full','true',false],['auto','false',true],['edits','false',true],['ask','false',true]]);
 assert.equal(await page.locator('#permissionNote').innerText(),'Gemini 不支持批准，始终完全放权');
 assert.equal(await page.locator('#permissionIcon').isVisible(),false,'and no mark on the model');
 await page.keyboard.press('Escape');
 const before=posts.length;await page.fill('#reply','继续');await page.press('#reply','Enter');
 for(let i=0;i<50&&posts.length===before;i++)await new Promise(r=>setTimeout(r,20));
 assert.equal(posts.at(-1).body.permission,undefined,'full access is what the computer assumes: nothing to send');
 await page.close();

 // The desktop workspace has no 权限, and its sends carry none.
 listing=windows;page=await openPage();
 await open(page,idle);await page.waitForSelector('[data-message-id="a1"]');
 await page.click('#modelButton');await frames(page);
 assert.equal(await page.locator('#permissionMenu').isVisible(),false);
 await page.close();

 assert.deepEqual(errors,[]);
 console.log('PASS: 权限 per session in the model menu, remembered, sent with the message; Gemini full only; 等你批准 in the list and header; approval card with 允许/本会话都允许/拒绝 answering the computer, late answers explained; none on the desktop workspace; 390/1280');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
