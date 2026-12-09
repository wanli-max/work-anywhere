const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace): a tapped notification always does something. While a send is in progress the machine
// switch waits for it (bounded) instead of being skipped; a machine or session that cannot be found is reported on the
// list-failure line (or under the composer when a conversation is open) instead of nothing happening. With one machine,
// the notification's machine id is the one on screen.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const tid=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
 const thread=(n,title)=>({id:tid(n),title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300});
 const providers=[{id:'claude',name:'Claude Code',ready:true}];
 const two=[{id:'217',label:'217'},{id:'218',label:'218'}];
 const lists={'217':[{id:'p217',name:'proj-on-217',provider:'claude',root:'/a',threads:[thread(1,'217 的会话')]}],
  '218':[{id:'p218',name:'proj-on-218',provider:'claude',root:'/b',threads:[thread(2,'218 的会话')]}]};
 let machines=two,holdSend=null;
 const openPage=async()=>{
  const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(8000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-send-mode','fast')});
  await page.route('**/*',async route=>{
   const request=route.request(),url=new URL(request.url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',device:machine,providers,projects:lists[machine],machines,machine}});
   if(request.method()==='POST'){posts.push(path);if(holdSend)await holdSend;return route.fulfill({status:202,json:{job_id:String(posts.length).padStart(32,'0'),thread_id:path.split('/')[4],status:'waiting'}})}
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'m'+path.split('/')[4].slice(-1),role:'assistant',text:'来自 '+machine}],next_cursor:null}});
   if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'running'}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  return page;
 };
 const sleep=ms=>new Promise(r=>setTimeout(r,ms));
 const open=(page,id)=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const notify=(page,id,machine)=>page.evaluate(([id,machine])=>{window.__notified=openFromNotification(id,machine).then(()=>'done')},[id,machine]);
 const failure=page=>page.evaluate(()=>({list:document.querySelector('#sendFailure').classList.contains('hidden')?'':document.querySelector('#sendFailure').textContent,
  composer:document.querySelector('#composeError').classList.contains('hidden')?'':document.querySelector('#composeError').textContent}));

 // A send to 217 is in progress when a notification for a 218 session is tapped: the switch waits for the send.
 let page=await openPage();
 await open(page,tid(1));await page.waitForSelector('[data-message-id="m1"]');
 let release;holdSend=new Promise(resolve=>{release=resolve});
 await page.fill('#reply','继续');await page.press('#reply','Enter');
 for(let i=0;i<100&&!posts.length;i++)await sleep(20);
 assert.equal(await page.evaluate(()=>directBusy),true,'the send is in progress');
 await notify(page,tid(2),'218');await sleep(600);
 assert.equal(await page.evaluate(()=>currentMachine),'217','still sending: the switch waits');
 holdSend=null;release();
 await page.waitForFunction(id=>currentMachine==='218'&&selectedThread?.id===id,tid(2));
 assert.equal(await page.evaluate(()=>window.__notified),'done');
 assert.deepEqual(await failure(page),{list:'',composer:''});
 await page.close();

 // A machine that is not in the list: said on the list-failure line.
 page=await openPage();
 await notify(page,tid(3),'217/130');await page.waitForFunction(()=>!document.querySelector('#sendFailure').classList.contains('hidden'));
 assert.deepEqual(await failure(page),{list:'打不开通知里的会话：机器列表里没有 217/130',composer:''});
 assert.equal(await page.evaluate(()=>currentMachine),'217');
 await page.close();

 // A session the machine does not list (after waiting for the list): said under the open conversation.
 page=await openPage();
 await open(page,tid(1));await page.waitForSelector('[data-message-id="m1"]');
 await notify(page,tid(9),'218');
 await page.waitForFunction(()=>window.__notified,null,{timeout:10000});
 assert.equal(await page.evaluate(()=>currentMachine),'218');
 assert.deepEqual(await failure(page),{list:'打不开通知里的会话：218 上没有找到这条会话',composer:''},'the switch closed the conversation, so the list line says it');
 await open(page,tid(2));await page.waitForSelector('[data-message-id="m2"]');
 await notify(page,tid(9),'');
 await page.waitForFunction(()=>window.__notified,null,{timeout:10000});
 assert.deepEqual((await failure(page)).composer,'打不开通知里的会话：218 上没有找到这条会话','with a conversation open, under the composer');
 await page.close();

 // One machine: the notification names it, and the session opens without switching.
 machines=[{id:'217',label:'217'}];
 page=await openPage();
 await page.evaluate(()=>{window.__entered=0;const enter=enterMachine;window.enterMachine=function(){window.__entered++;return enter.apply(this,arguments)}});
 await notify(page,tid(1),'217');
 await page.waitForFunction(id=>selectedThread?.id===id,tid(1));
 assert.deepEqual([await page.evaluate(()=>[currentMachine,window.__entered]),await failure(page)],[['',0],{list:'',composer:''}]);
 await page.close();

 assert.deepEqual(errors,[]);
 console.log('PASS: a tapped notification waits for a send in progress before switching machines, reports a missing machine or session, and opens directly with one machine');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
