const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// 运行中发送 (Settings, CLI workspaces only). 排队 is the default. With 直接插入, while a turn runs the button reads 发送 and
// Enter puts the message into that turn at once (mode 'steer', or 'insert' for Claude); it shows as sent right away, or
// as queued when the bridge queued it instead. 排队 keeps 排队发送 and mode 'queue'.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const busy='22222222-2222-2222-2222-222222222222',idle='11111111-1111-1111-1111-111111111111',gemini='33333333-3333-3333-3333-333333333333';
 const thread=(id,title,running,extra={})=>({id,title,provider:'claude',model:'default',status:{type:running?'active':'idle'},runtime_phase:running?'running':'idle',queued_count:0,can_stop_current:running,interrupt_control:running?{job_id:'a'.repeat(32),turn_id:'turn-1'}:null,updated_at:300,...extra});
 const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}];
 const cli={provider:'multi',device:'217',providers,projects:[{id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[thread(busy,'Busy chat',true),thread(idle,'Idle chat',false)]},
  {id:'gemini-notes',name:'notes',provider:'gemini',root:'/home/u/notes',threads:[{...thread(gemini,'Gemini chat',true),provider:'gemini'}]}]};
 const windows={provider:'codex',device:'Windows',projects:[{id:'p1',name:'work',threads:[{...thread(busy,'Busy desktop chat',true),provider:'codex',can_stop_current:false,interrupt_control:null}]}]};
 const stopped={json:{job_id:'a'.repeat(32),turn_id:'turn-1',status:'interrupt_requested',queue_preserved:true}};
 let listing=cli,answer=null,stopReply=stopped,hold=null;
 const history={[busy]:[{id:'a1',role:'assistant',text:'进行中的回复'}],[idle]:[{id:'a1',role:'assistant',text:'上一轮的回复'}],[gemini]:[{id:'a1',role:'assistant',text:'Gemini 的回复'}]};
 const openPage=async(init='')=>{
  const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>{errors.push('dialog: '+d.message());void d.dismiss()});
  await page.addInitScript(init=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude');if(init)localStorage.setItem('workanywhere-running-send',init)},init);
  await page.route('**/*',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/login')return route.fulfill({contentType:'text/html',body:'<!doctype html><title>login</title>'});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:listing});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'},{id:'default',name:'默认',provider:'gemini'}]}});
   if(path==='/api/auth/session')return route.fulfill({json:{remembered:true}});
   if(request.method()==='POST'){
    const body=JSON.parse(request.postData()||'null');posts.push({path,body});
    if(path==='/api/auth/logout')return route.fulfill({json:{}});
    if(path.endsWith('/interrupt'))return route.fulfill(stopReply);
    const reply=answer?answer(body,path):null;answer=null;
    if(hold){const wait=hold;hold=null;await wait}
    if(reply)return route.fulfill(reply);
    return route.fulfill({status:202,json:{job_id:String(posts.length).repeat(32),thread_id:path.split('/')[4],status:'waiting'}});
   }
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:history[path.split('/')[4]]||[],next_cursor:null}});
   if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'running',thread_id:busy}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  return page;
 };
 const open=(page,id)=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const frames=page=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const sendText=page=>page.locator('#send').innerText();
 const userBubbles=(page,text)=>page.locator('#messages .bubble.user').filter({hasText:text});
 const liveTexts=page=>page.locator('#live .bubble').allTextContents();
 const steered=(id,mid)=>()=>({status:202,json:{job_id:'r'.repeat(32),thread_id:id,status:'steered',message_id:mid}});

 let page=await openPage();
 // Settings: 运行中发送, 排队 by default.
 await page.click('#settingsButton');
 assert.equal(await page.locator('#runningSendOptions').isVisible(),true,'the CLI workspace offers the choice');
 assert.equal(await page.locator('#runningSendOptions legend').innerText(),'运行中发送');
 assert.deepEqual(await page.locator('#runningSendOptions label').evaluateAll(list=>list.map(l=>[l.querySelector('input').value,l.querySelector('input').checked,l.firstChild.nextSibling.firstChild.textContent])),
  [['queued',true,'排队'],['steer',false,'直接插入']]);
 await page.click('#settingsClose');
 await open(page,busy);await page.waitForSelector('[data-message-id="a1"]');
 await page.fill('#reply','默认排队');
 assert.equal(await sendText(page),'排队发送','排队 is the default');
 await page.fill('#reply','');
 // 直接插入 is chosen in Settings and applies at once.
 await page.click('#settingsButton');await page.locator('#runningSendOptions input[value="steer"]').check();
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-running-send')),'steer');
 await page.click('#settingsClose');

 // A running session: an empty box still stops it; with text the button reads 发送, with the small stop button beside it.
 await open(page,busy);await page.waitForSelector('[data-message-id="a1"]');
 assert.equal(await sendText(page),'■ 停止');
 await page.fill('#reply','顺便把测试也跑一遍');
 assert.equal(await sendText(page),'发送','not 排队发送');
 assert.equal(await page.locator('#stop').isVisible(),true);
 // Enter sends at once into the turn; the message shows right away as sent, with no queued note.
 answer=steered(busy,'m-1');
 await page.locator('#reply').press('Enter');
 await page.waitForFunction(()=>document.querySelector('[data-message-id="local:steer:m-1"]'));
 assert.deepEqual(posts.at(-1),{path:'/api/codex/threads/'+busy+'/turns',body:{text:'顺便把测试也跑一遍',confirmed:true,model:'default',mode:'insert'}});
 assert.equal(await page.evaluate(()=>document.querySelector('#confirmDialog').open),false);
 assert.equal(await page.inputValue('#reply'),'');
 assert.equal(await sendText(page),'■ 停止','the box is empty again');
 assert(!(await liveTexts(page)).some(text=>text.includes('任务已收到')),'nothing says it waits');
 assert.equal(await page.evaluate(()=>[...document.querySelectorAll('#messages .bubble')].at(-1).dataset.messageId),'local:steer:m-1','it is the newest message');
 // The bridge's history brings it in under its own id: still one bubble.
 history[busy]=[{id:'a1',role:'assistant',text:'进行中的回复'},{id:'m-1',role:'user',text:'顺便把测试也跑一遍'}];
 await page.evaluate(()=>queueSync({history:true}));
 await page.waitForFunction(()=>document.querySelector('[data-message-id="m-1"]'));
 assert.equal(await userBubbles(page,'顺便把测试也跑一遍').count(),1,'no duplicate once the history has it');
 // A current-turn interrupt does not withdraw a steered message or manufacture a new draft.
 answer=steered(busy,'m-2');
 await page.fill('#reply','还没被接收的');await page.click('#send');
 await page.waitForFunction(()=>document.querySelector('[data-message-id="local:steer:m-2"]'));
 assert.equal(await sendText(page),'■ 停止');await page.click('#send');await page.waitForFunction(()=>!stopBusy);
 assert.equal(await page.inputValue('#reply'),'');
 assert.equal(await page.locator('[data-message-id="local:steer:m-2"]').count(),1);
 stopReply=stopped;await page.fill('#reply','');
 // The history can bring it in before the bridge has answered (a Codex turn has to take it first): still one bubble.
 answer=steered(busy,'m-3');let release;hold=new Promise(resolve=>release=resolve);
 const sentBefore=posts.length;
 await page.fill('#reply','历史先到的');await page.click('#send');
 for(let i=0;posts.length===sentBefore;i++){assert(i<250,'the POST never arrived');await page.waitForTimeout(20)}
 history[busy]=[...history[busy],{id:'m-3',role:'user',text:'历史先到的'}];
 await page.evaluate(()=>queueSync({history:true}));
 await page.waitForFunction(()=>document.querySelector('[data-message-id="m-3"]'));
 release();
 await page.waitForFunction(()=>document.querySelector('#reply').value==='');await page.waitForTimeout(100);
 assert.equal(await userBubbles(page,'历史先到的').count(),1,'no second bubble for a message the history already shows');

 // A closing turn refuses an insertion. Only a new explicit queue choice may create another job.
 const beforeClosing=posts.length;
 answer=()=>({status:409,json:{error:'当前轮次无法接收插入，消息未排队。'}});
 await page.fill('#reply','再补一句');await page.click('#send');await page.waitForFunction(()=>!directBusy);
 assert.deepEqual(posts.slice(beforeClosing).map(p=>p.body.mode),['insert']);
 assert.equal(await page.inputValue('#reply'),'再补一句');
 assert((await page.locator('#composeError').innerText()).includes('未排队'));

 // An older bridge cannot promise insertion. Never resend the text as a queued job.
 answer=()=>({status:400,json:{error:'无效模型或执行模式'}});
 const before=posts.length;
 await page.fill('#reply','旧桥接保留草稿');await page.click('#send');await page.waitForFunction(()=>!directBusy);
 assert.deepEqual(posts.slice(before).map(p=>p.body.mode),['insert']);
 assert.equal(await page.inputValue('#reply'),'旧桥接保留草稿');
 assert((await page.locator('#composeError').innerText()).includes('未排队'));
 // Other refusals are shown, and the text stays.
 answer=()=>({status:409,json:{error:'这条会话正在本机工具中运行，请等待完成后再续聊'}});
 await page.fill('#reply','被拒绝的');await page.click('#send');
 await page.waitForSelector('#composeError:not(.hidden)');
 assert.equal(await page.locator('#composeError').innerText(),'发送失败：这条会话正在本机工具中运行，请等待完成后再续聊');
 assert.equal(await page.inputValue('#reply'),'被拒绝的');
 assert.equal(posts.at(-1).body.mode,'insert','sent once, not again');
 await page.fill('#reply','');

 // The composer row still fits on phones while a turn runs with text.
 for(const width of [390,320]){
  await page.setViewportSize({width,height:800});await page.fill('#reply','顺便把测试也跑一遍');await frames(page);await frames(page);
  const row=await page.evaluate(()=>{const row=document.querySelector('#composerWrap .compose-actions'),r=row.getBoundingClientRect();
   const items=[...row.children].filter(e=>!e.classList.contains('compose-spacer')).map(e=>e.classList.contains('model-picker')?e.querySelector('#modelButton'):e).filter(e=>e.getClientRects().length&&e.getBoundingClientRect().width>0).map(e=>({id:e.id,box:e.getBoundingClientRect()}));
   // A phone's compact row (14397b3) puts the model on a line of its own: boxes overlap only if they share both axes.
   const overlaps=[];for(const [i,a] of items.entries())for(const b of items.slice(i+1))if(a.box.right>b.box.left+0.5&&b.box.right>a.box.left+0.5&&a.box.bottom>b.box.top+0.5&&b.box.bottom>a.box.top+0.5)overlaps.push(a.id+'/'+b.id);
   return {inside:items.every(({box})=>box.left>=r.left-0.5&&box.right<=r.right+0.5),overlaps,send:document.querySelector('#send').textContent,stop:!document.querySelector('#stop').classList.contains('hidden')}});
  assert.deepEqual(row,{inside:true,overlaps:[],send:'发送',stop:true},width+'px '+JSON.stringify(row));
 }
 await page.setViewportSize({width:1280,height:900});await page.fill('#reply','');

 // The list can still say idle after a Claude turn has started on the server.
 await open(page,idle);await page.waitForSelector('[data-message-id="a1"]');
 const acceptRunning=(id,mid)=>(body)=>body.mode==='insert'?steered(id,mid)():{status:202,json:{job_id:'b'.repeat(32),thread_id:id,status:'waiting'}};
 answer=acceptRunning(idle,'late-list');
 await page.fill('#reply','状态列表还没更新');await page.locator('#reply').press('Enter');
 await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 assert.equal(posts.at(-1).body.mode,'insert','Claude decides whether its turn is still writable');
 await page.waitForSelector('[data-message-id="local:steer:late-list"]');

 // Confirmation mode lets the user keep their insertion preference or explicitly queue this message.
 await page.click('#settingsButton');await page.locator('input[name="sendMode"][value="confirm"]').check();await page.click('#settingsClose');
 await open(page,busy);await page.fill('#reply','核对后直接插入');await page.click('#send');
 assert.equal(await page.locator('#deliveryModes input:checked').inputValue(),'insert');
 assert.equal(await page.locator('#deliveryModes input:checked + span').innerText(),'直接插入');
 answer=acceptRunning(busy,'confirmed');await page.click('#confirmSend');
 await page.waitForSelector('[data-message-id="local:steer:confirmed"]');
 assert.equal(posts.at(-1).body.mode,'insert');
 await page.fill('#reply','这条单独排队');await page.click('#send');await page.locator('#deliveryModes input[value="queue"]').check();
 answer=()=>({status:202,json:{job_id:'e'.repeat(32),thread_id:busy,status:'waiting'}});
 await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
 assert.equal(posts.at(-1).body.mode,'queue');
 await page.click('#settingsButton');await page.locator('input[name="sendMode"][value="fast"]').check();await page.click('#settingsClose');

 // Gemini ACP supports mid-turn steering under 直接插入 (and falls back cleanly if an older bridge queues it).
 await page.evaluate(()=>{document.querySelector('#providerSwitch [data-provider="gemini"]')?.click()});
 await open(page,gemini);await page.waitForSelector('[data-message-id="a1"]');
 await page.fill('#reply','给 Gemini 的插话');
 assert.equal(await sendText(page),'发送');
 answer=steered(gemini,'g-1');
 await page.click('#send');await page.waitForFunction(()=>document.querySelector('[data-message-id="local:steer:g-1"]'));
 assert.equal(posts.at(-1).body.mode,'steer');
 // If a non-ACP or legacy bridge queues it instead, show the queued notice cleanly.
 answer=()=>({status:202,json:{job_id:'g'.repeat(32),thread_id:gemini,status:'waiting',steer:'queued'}});
 await page.fill('#reply','旧桥接排队');await page.click('#send');await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 assert.equal(posts.at(-1).body.mode,'steer');
 assert((await liveTexts(page)).some(text=>text.includes('这条消息已排队')),'queued fallback notice shown');

 // 排队: today's behaviour, applied at once and kept across a reload.
 await open(page,gemini);await page.waitForSelector('[data-message-id="a1"]');
 await page.fill('#reply','Gemini 排队');
 await page.click('#settingsButton');await page.locator('#runningSendOptions input[value="queued"]').check();
 await page.click('#settingsClose');
 assert.equal(await sendText(page),'排队发送','Gemini queues under 排队');
 await page.click('#send');await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 assert.equal(posts.at(-1).body.mode,'queue');

 await open(page,busy);await page.waitForSelector('[data-message-id="a1"]');
 await page.fill('#reply','排队的');
 await page.click('#settingsButton');await page.locator('#runningSendOptions input[value="queued"]').check();
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-running-send')),'queued');
 await page.click('#settingsClose');
 assert.equal(await sendText(page),'排队发送','the open composer follows the choice at once');
 await page.click('#send');await page.waitForFunction(()=>document.querySelector('#reply').value==='');
 assert.equal(posts.at(-1).body.mode,'queue');
 await page.reload();await page.waitForFunction(()=>projects.length>0);
 await open(page,busy);await page.waitForSelector('[data-message-id="a1"]');await page.fill('#reply','还是排队');
 assert.equal(await sendText(page),'排队发送','the choice survives a reload');
 await page.click('#settingsButton');
 assert.equal(await page.locator('#runningSendOptions input[value="queued"]').isChecked(),true);
 // Signing out keeps it, like the colour theme.
 await page.evaluate(()=>localStorage.setItem('workanywhere-swr-test','account cache'));
 await page.click('#signOut');await page.waitForURL('**/login');
 assert.deepEqual(await page.evaluate(()=>[localStorage.getItem('workanywhere-running-send'),localStorage.getItem('workanywhere-swr-test')]),['queued',null]);
 await page.close();

 // The desktop workspace (the admin's page) has no such choice, and keeps 发送 with its confirmation dialog.
 listing=windows;page=await openPage();
 await page.click('#settingsButton');
 assert.equal(await page.locator('#runningSendOptions').isVisible(),false,'not on the desktop workspace');
 await page.click('#settingsClose');
 await open(page,busy);await page.fill('#reply','继续');
 assert.equal(await sendText(page),'发送');
 await page.click('#send');
 assert.equal(await page.evaluate(()=>document.querySelector('#confirmDialog').open),true);
 await page.close();

 assert.deepEqual(errors,[]);
 console.log('PASS: 运行中发送 defaults to 排队; 直接插入 sends into the running turn at once for Claude, Codex and Gemini ACP (发送, shown as sent, or queued fallback); 排队 queues; Claude uses live bridge state even with an idle listing; confirmation can steer or queue; setting kept across reload and sign-out; not on the desktop workspace');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
