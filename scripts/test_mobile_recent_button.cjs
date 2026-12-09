const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// 最近 at the top right of a conversation, in the CLI workspace and on the desktop page alike: a clock, 最近, how many
// run, and the unread count as a badge. It opens 近期会话: the latest ten by message time plus older sessions needing attention;
// the open one is marked, and picking another jumps to it.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[];
 const now=Math.floor(Date.now()/1000);
 const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
 const thread=(n,extra={})=>({id:id(n),title:'会话 '+n,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:now-n*600,...extra});
 const threads=Array.from({length:14},(_,i)=>thread(i+1));
 threads[5]={...threads[5],status:{type:'active'},runtime_phase:'running'};
 // 12 is an old conversation somebody just replied to. Renaming 1 changed only its metadata.
 threads[11].created_at=now-86400;
 threads[11].last_message_at=new Date((now-10)*1000).toISOString();
 threads[0].last_message_at=now-86400;
 const cli={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true}],projects:[
  {id:'p1',name:'work-anywhere',provider:'claude',root:'/home/u/wa',threads:threads.slice(0,7)},
  {id:'p2',name:'mat_llm',provider:'claude',root:'/home/u/mat',threads:threads.slice(7)}]};
 const desktop={device:'Windows',projects:[{id:'p1',name:'work-anywhere',threads:threads.slice(0,7).map(t=>({...t,provider:undefined}))}]};
 const start=async(listing,width)=>{
  const page=await browser.newPage({viewport:{width,height:width<500?844:900}});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
  await page.route('**/*',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects')return route.fulfill({json:listing});
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',phase:'final_answer',text:'答'}],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
  await page.evaluate(n=>{const found=findThread(n);return openThread(found.project,found.thread)},id(3));
  await page.waitForSelector('[data-message-id="a1"]');
  return page;
 };
 const button=page=>page.evaluate(()=>{
  // At the header's right edge, inside its padding (32px from 1024px up in the admin's widescreen layout, 96e08d9).
  const b=document.querySelector('#runningSummary'),headEl=document.querySelector('.chat-head'),head=headEl.getBoundingClientRect(),r=b.getBoundingClientRect(),pad=parseFloat(getComputedStyle(headEl).paddingRight);
  return {shown:r.width>0&&getComputedStyle(b).display!=='none',text:b.querySelector('#runningLabel').textContent,icon:!!b.querySelector('svg.recent-icon'),
   rightEdge:head.right-pad-r.right<=16,top:Math.abs((r.top+r.bottom)/2-(head.top+head.bottom)/2)<head.height/2,label:b.getAttribute('aria-label')};
 });

 for(const width of [390,1280]){
  const page=await start(cli,width);
  assert.deepEqual(await button(page),{shown:true,text:'最近 · 运行 1',icon:true,rightEdge:true,top:true,label:'最近会话，1 个任务正在运行'},width+': top right of the conversation');
  await page.evaluate(n=>{completionUnread[n]='1';renderSidebar()},id(14));
  assert.equal(await page.locator('#notificationCount').innerText(),'1','unread as a badge');
  assert.match(await page.locator('#runningSummary').getAttribute('aria-label'),/1 个会话有新消息$/);
  // The list's own 近期会话 section (the admin's 4e23f77) keeps the five latest that are neither running nor unread; 最近 has ten.
  assert.deepEqual(await page.locator('#recentTasks .thread-title').allTextContents(),['会话 12','会话 2','会话 3','会话 4','会话 5'],'the list\'s 近期会话 section: five, by message time, without the running and the unread');
  await page.click('#runningSummary');
  assert.equal(await page.locator('#activityTitle').innerText(),'近期会话');
  // Status adds a badge and keeps 14 accessible, while every row follows message time.
  assert.deepEqual(await page.locator('#activityItems .thread-title').allTextContents(),
   ['会话 12','会话 2','会话 3','会话 4','会话 5','会话 6','会话 7','会话 8','会话 9','会话 10','会话 14']);
  assert.deepEqual(await page.locator('#activityItems .thread.active .thread-title').allTextContents(),['会话 3'],'the open one is marked');
  assert.equal(await page.locator('#activityDialog').evaluate(d=>d.scrollWidth<=d.clientWidth),true,'fits at '+width);
  assert.equal(await page.locator('#activityItems .thread-time').first().getAttribute('data-time'),String((now-10)*1000));
  // Only the message timestamp changes in the next project-list response, while the popup is open.
  threads[0].last_message_at=(now-1)*1000;
  await page.evaluate(()=>loadProjects(true));
  assert.equal(await page.locator('#activityItems .thread-title').first().innerText(),'会话 1');
  threads[0].last_message_at=now-86400;
  await page.evaluate(()=>loadProjects(true));
  await page.screenshot({path:'/tmp/wa-recent-button-'+width+'.png'});
  await page.locator('#activityItems .thread').filter({hasText:'会话 10'}).click();
  assert.equal(await page.locator('#activityDialog').evaluate(d=>d.open),false,'picking one closes the list');
  await page.waitForFunction(n=>selectedThread?.id===n,id(10));
  assert.equal(await page.locator('#threadTitle').innerText(),'会话 10','and jumps to it');
  await page.close();
 }

 // The desktop page shows the same 最近.
 const page=await start(desktop,1280);
 assert.deepEqual(await button(page).then(b=>[b.shown,b.text,b.icon,b.rightEdge]),[true,'最近 · 运行 1',true,true]);
 await page.click('#runningSummary');
 assert.equal(await page.locator('#activityItems .thread-title').first().innerText(),'会话 2');
 await page.close();

 assert.deepEqual(errors,[]);
 console.log('PASS: 最近 at the top right in the CLI and desktop pages, running count and unread badge, latest message first with status badges, open one marked, jump on pick, 390/1280');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
