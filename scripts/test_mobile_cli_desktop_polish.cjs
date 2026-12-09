const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// The CLI workspace in a computer's browser follows the phone page. From 1024px up the list follows the admin's widescreen
// layout (96e08d9, 2026-12-08: clamp(340px,24vw,430px), from 1680px clamp(380px,22vw,460px)); below that it is as wide
// as Jonty's rule makes it. The desktop workspace (the admin's page) has its own clamp(330px,24vw,420px)
// (test_desktop_matches_admin.cjs).
const now=Math.floor(Date.now()/1000);
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const RUN=1,IDLE=2;
const thread=(n,title,extra={})=>({id:id(n),title,provider:'claude',model:'default',status:{type:'idle'},updated_at:now-3*86400,...extra});
const cliListing=()=>({provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}],projects:[
 {id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[
  thread(RUN,'Running analysis of the very long experiment name that will not fit',{status:{type:'active'},runtime_phase:'running',updated_at:now-60}),
  thread(IDLE,'Idle chat')]}]});
const phone={viewport:{width:390,height:844},isMobile:true,hasTouch:true};

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 const errors=[],posts=[];let usageFails=false,usageHits=0;
 // A fresh context per page: no storage leaks from one workspace into the next.
 const open=async(options,listing=cliListing())=>{
  const context=await browser.newContext(options),page=await context.newPage();page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(route.request().method()==='POST'){posts.push({path,body:route.request().postDataJSON()});return route.fulfill({status:202,json:{job_id:'a'.repeat(32),thread_id:path.split('/')[4],status:'waiting'}})}
   if(path==='/api/codex/projects')return route.fulfill({json:listing});
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'}]}});
   if(path==='/api/codex/usage'&&(usageHits++,usageFails))return route.fulfill({status:500,json:{error:'boom'}});
   if(path==='/api/codex/usage')return route.fulfill({json:{usageByProvider:{claude:{rateLimitsByLimitId:{0:{limitName:'Claude',primary:{windowDurationMins:300,usedPercent:35,resetsAt:now+7200},secondary:{windowDurationMins:10080,usedPercent:82,resetsAt:now+3*86400}}}}}}});
   // Enough history to scroll: forty short turns, the last answer a1.
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[...Array.from({length:40},(_,k)=>[{id:'u'+k,role:'user',text:'第 '+k+' 轮的问题'},{id:'a'+(k+2),role:'assistant',phase:'final_answer',text:'第 '+k+' 轮的回答\n\n- 一\n- 二'}]).flat(),{id:'u1',role:'user',text:'你好'},{id:'a1',role:'assistant',phase:'final_answer',text:'好的'}],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  await page.goto('http://workanywhere.test/');await page.waitForSelector('#runningTasks .thread');await frames(page);
  return page;
 };
 const frames=page=>page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
 const openRunning=async page=>{await page.locator('#runningTasks .thread').first().click();await page.waitForSelector('[data-message-id="a1"]');await frames(page)};
 const box=(page,selector)=>page.locator(selector).first().evaluate(e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,width:r.width}});
 const titleRoom=page=>page.locator('#runningTasks .thread-title').first().evaluate(e=>e.clientWidth);
 try{
  // 1. The list is as wide as the admin's widescreen layout makes it, and a running title gets all of that width but what a
  // phone's row also takes; a narrow window's conversation is left as it was.
  let page=await open(phone);
  const phoneRoom=await titleRoom(page);await page.context().close();
  const clamp=(min,value,max)=>Math.min(max,Math.max(min,value));
  for(const [width,expected] of [[1280,clamp(340,0.24*1280,430)],[1440,clamp(340,0.24*1440,430)],[1920,clamp(380,0.22*1920,460)]]){
   page=await open({viewport:{width,height:900}});
   const sidebar=(await box(page,'.sidebar')).width,room=await titleRoom(page);
   assert.ok(Math.abs(sidebar-expected)<=1,`at ${width}px the list is ${expected}px wide (got ${sidebar})`);
   assert.ok(room>=phoneRoom-(390-sidebar)-4,`at ${width}px a running title gets the room a phone's row would at that width (${room}px vs ${phoneRoom}px at 390px)`);
   await page.context().close();
  }
  for(const width of [701,800,1024]){
   page=await open({viewport:{width,height:768}});await openRunning(page);
   const sidebar=(await box(page,'.sidebar')).width,chat=(await box(page,'.chat')).width;
   assert.ok(sidebar>=300&&chat>=400,`at ${width}px the conversation keeps at least 400px (list ${sidebar}, chat ${chat})`);
   const row=await page.evaluate(()=>{const actions=document.querySelector('#composerWrap .compose-actions'),send=document.getElementById('send').getBoundingClientRect(),c=actions.getBoundingClientRect();return {fits:actions.scrollWidth<=actions.clientWidth,send:send.right<=c.right+0.5&&send.width>0}});
   assert.deepEqual(row,{fits:true,send:true},`at ${width}px the composer row fits`);
   await page.context().close();
  }
  page=await open({viewport:{width:1280,height:900}},{...cliListing(),desktop_ui:true});
  assert.equal((await box(page,'.sidebar')).width,330,'the desktop workspace keeps its own list width (330px at 1280px)');
  await page.context().close();

  // 3. Why a tool cannot be picked is written on its button (a tooltip never shows on a phone): 待登录 or 未接入.
  const outTools=listing=>({...listing,providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:false},{id:'gemini',name:'Gemini · 待登录',ready:false,status:'signed_out'}]});
  for(const options of [phone,{viewport:{width:1280,height:900}}]){
   page=await open(options,outTools(cliListing()));
   const states=await page.evaluate(()=>[...document.querySelectorAll('#providerSwitch button')].map(button=>{
    // Faded as a whole (a disabled button's .4), the reason would be hard to read: it keeps full strength.
    const opacity=e=>e?Number(getComputedStyle(e).opacity)*opacity(e.parentElement):1;
    const state=button.querySelector('.tool-state'),b=button.getBoundingClientRect(),s=state?.getBoundingClientRect();
    return [button.dataset.provider,state?state.innerText:null,state?s.width>0&&s.left>=b.left&&s.right<=b.right+0.5&&opacity(state)>=0.9:null];
   }));
   assert.deepEqual(states,[['codex','未接入',true],['gemini','待登录',true],['claude',null,null]],`at ${options.viewport.width}px a tool that is out says why on its button`);
   assert.equal(await page.locator('#providerSwitch [data-provider="gemini"]').getAttribute('aria-label'),'Gemini · 待登录','the accessible name keeps the reason');
   await page.context().close();
  }
  page=await open({viewport:{width:1280,height:900}},{...outTools(cliListing()),desktop_ui:true});
  assert.equal(await page.locator('#providerSwitch .tool-state').count(),0,'the desktop workspace keeps the reason in the tooltip');
  await page.context().close();

  // 4. "↓ 回到最新" sits just above the composer, whatever its height (a long draft, a note above it), never over it.
  for(const options of [phone,{viewport:{width:1280,height:900}}]){
   page=await open(options);await openRunning(page);
   const jump=async lines=>{
    await page.fill('#reply',Array.from({length:lines},(_,k)=>'第 '+(k+1)+' 行').join('\n'));
    await page.locator('#history').hover();await page.mouse.wheel(0,-600);await page.waitForFunction(()=>!document.getElementById('jumpBottom').classList.contains('hidden'));await frames(page);
    return page.evaluate(()=>Math.round(document.getElementById('composerWrap').getBoundingClientRect().top-document.getElementById('jumpBottom').getBoundingClientRect().bottom));
   };
   for(const lines of [1,7]){const gap=await jump(lines);assert.ok(gap>=8&&gap<=16,`at ${options.viewport.width}px with a ${lines}-line draft the button is 8–16px above the composer (got ${gap})`)}
   // Growing the draft while the button shows moves it up with the composer, without a scroll.
   await page.fill('#reply','一');await frames(page);await page.fill('#reply','一\n二\n三\n四\n五');await frames(page);
   const grown=await page.evaluate(()=>Math.round(document.getElementById('composerWrap').getBoundingClientRect().top-document.getElementById('jumpBottom').getBoundingClientRect().bottom));
   assert.ok(grown>=8&&grown<=16,`at ${options.viewport.width}px the button follows a growing draft (got ${grown})`);
   await page.evaluate(()=>document.getElementById('localNote').classList.remove('hidden'));
   const gap=await jump(3);assert.ok(gap>=8&&gap<=16,`at ${options.viewport.width}px a note above the composer pushes the button up too (got ${gap})`);
   await page.context().close();
  }

  // 5. A touch screen keeps :hover after a tap, so the CLI workspace's hover looks need a pointer that can hover; a mouse
  // still gets them. The desktop workspace keeps them everywhere.
  const hoverLook=async(page,selectors)=>{
   // The themes' send buttons are gradients (cd4aaea): their hover changes the background image, not the colour.
   const look=selector=>page.locator(selector).first().evaluate(e=>{const style=getComputedStyle(e);return style.backgroundColor+' '+style.backgroundImage+' '+style.color});
   const changed={};
   for(const selector of selectors){const before=await look(selector);await page.locator(selector).first().hover();await page.waitForTimeout(250);changed[selector]=await look(selector)!==before;await page.mouse.move(1,1);await page.waitForTimeout(250)}
   return changed;
  };
  const listParts=['details.project > summary','#runningTasks .thread','#newButton','#settingsButton'],chatParts=['#modelButton','#quota','#messages .copy-message','#send'];
  const every=(parts,value)=>Object.fromEntries(parts.map(part=>[part,value]));
  // #quota is the CLI's button only while there is no number to show (with numbers the admin's 周/5H rings take its place,
  // c02a7db): a failed read keeps it on screen here.
  for(const [options,hover] of [[phone,false],[{viewport:{width:1280,height:900}},true]]){
   usageFails=true;page=await open(options);
   assert.deepEqual(await hoverLook(page,listParts),every(listParts,hover),`at ${options.viewport.width}px the list ${hover?'shows':'keeps no'} hover looks`);
   await page.evaluate(i=>{const f=findThread(i);return openThread(f.project,f.thread)},id(IDLE));await page.waitForSelector('[data-message-id="a1"]');await page.fill('#reply','草稿');await frames(page);
   assert.deepEqual(await hoverLook(page,chatParts),every(chatParts,hover),`at ${options.viewport.width}px the composer ${hover?'shows':'keeps no'} hover looks`);
   await page.context().close();usageFails=false;
  }
  page=await open(phone,{...cliListing(),desktop_ui:true});
  assert.deepEqual(await hoverLook(page,['details.project > summary']),{'details.project > summary':true},'the desktop workspace is unchanged on a touch screen');
  await page.context().close();

  // 6. A failed first quota read shows where the rings would be (the reason in the tooltip) and in the model menu; opening the
  // menu reads again at once instead of after the usual minute. A failure after a good read keeps the rings and says so in the menu.
  for(const options of [phone,{viewport:{width:1280,height:900}}]){
   usageFails=true;usageHits=0;
   page=await open(options);await page.waitForFunction(()=>usageCheckedAt&&!usageBusy);await openRunning(page);
   // The rings with numbers are the admin's 周/5H in #usage (c02a7db); a phone's compact row (14397b3) keeps the hollow ring
   // without its words, the reason in its name.
   const quota=()=>page.evaluate(()=>{const q=document.getElementById('quota'),r=q.getBoundingClientRect();return {text:q.innerText.replace(/\s+/g,' ').trim(),name:q.getAttribute('aria-label'),shown:r.width>0&&r.height>0,rings:document.querySelectorAll('#quota .quota-item,#usage .usage-week').length,title:q.title}});
   const phoneRow=options.viewport.width<=480;
   assert.deepEqual(await quota(),{text:phoneRow?'':'额度读取失败',name:'额度读取失败，打开模型菜单重新读取',shown:true,rings:0,title:'额度暂时无法读取：boom'},`at ${options.viewport.width}px a failed first read says so in place of the rings`);
   const hits=usageHits;usageFails=false;
   await page.click('#quota');await page.waitForFunction(()=>document.querySelectorAll('#usage .usage-week').length===2);
   assert.equal(usageHits,hits+1,'opening the menu reads the quota again at once');
   assert.equal(await page.locator('#usageDetail .usage-row').count(),2,'and the menu shows the reading');
   assert.equal((await quota()).title.includes('额度暂时无法读取'),false,'the failure note goes once a read works');
   await page.keyboard.press('Escape');
   usageFails=true;await page.evaluate(()=>loadUsage(true));await page.waitForFunction(()=>!usageBusy);
   assert.equal((await quota()).rings,2,'a later failure keeps the rings');
   assert.equal(await page.locator('#usageDetail .usage-note').textContent(),'（未能刷新）额度暂时无法读取：boom','and says so in the menu');
   await page.context().close();
  }
  usageFails=false;

  // 7. A phone held sideways (844×390, touch) gets the phone's layout: the list alone, then the conversation alone with 返回,
  // instead of a side-by-side page with about 180px of history. A computer window that short, a touch tablet and the desktop
  // workspace keep theirs.
  const sideways={viewport:{width:844,height:390},isMobile:true,hasTouch:true};
  const layout=page=>page.evaluate(()=>{const shown=id=>{const e=document.querySelector(id);return !!e&&e.getClientRects().length>0&&getComputedStyle(e).display!=='none'};
   return {list:shown('.sidebar'),chat:shown('.chat'),back:shown('#back'),hint:shown('#jobStatus'),history:Math.round(document.getElementById('history').getBoundingClientRect().height)}});
  page=await open(sideways);
  let seen=await layout(page);
  assert.deepEqual([seen.list,seen.chat],[true,false],'sideways phone: the list fills the screen');
  await openRunning(page);seen=await layout(page);
  assert.deepEqual([seen.list,seen.chat,seen.back,seen.hint],[false,true,true,false],'then the conversation alone, with 返回 and no hint');
  assert.ok(seen.history>=200,`the history gets the height (got ${seen.history}px)`);
  await page.click('#back');seen=await layout(page);
  assert.deepEqual([seen.list,seen.chat],[true,false],'返回 goes back to the list');
  await page.context().close();
  for(const [options,label] of [[{viewport:{width:844,height:390}},'a short computer window'],[{viewport:{width:1024,height:768},isMobile:true,hasTouch:true},'a touch tablet']]){
   page=await open(options);await openRunning(page);seen=await layout(page);
   assert.deepEqual([seen.list,seen.chat,seen.back],[true,true,false],label+' keeps the list beside the conversation');
   await page.context().close();
  }
  page=await open(sideways,{...cliListing(),desktop_ui:true});await openRunning(page);seen=await layout(page);
  assert.deepEqual([seen.list,seen.chat],[true,true],'the desktop workspace keeps its layout on a sideways phone');
  await page.context().close();

  // 8. A touch tablet wider than a phone (an iPad) shows the composer hint: Enter stays a new line there (the page cannot tell a
  // keyboard case from the on-screen keyboard, and a stray Enter would send half an instruction), Ctrl/⌘+Enter sends.
  const hint=page=>page.locator('#jobStatus').innerText();
  const typeAndPress=async(page,key)=>{posts.length=0;await page.fill('#reply','第一行');await page.locator('#reply').press(key);await page.waitForTimeout(300);return {posts:posts.length,draft:await page.inputValue('#reply')}};
  page=await open({viewport:{width:1024,height:768},isMobile:true,hasTouch:true});
  await page.evaluate(i=>{const f=findThread(i);return openThread(f.project,f.thread)},id(IDLE));await page.waitForSelector('[data-message-id="a1"]');
  assert.equal(await hint(page),'Ctrl/⌘+Enter 发送，Enter 换行。','a touch tablet says how to send from a keyboard');
  assert.deepEqual(await typeAndPress(page,'Enter'),{posts:0,draft:'第一行\n'},'Enter is a new line on a touch screen');
  assert.deepEqual(await typeAndPress(page,'Control+Enter'),{posts:1,draft:''},'Ctrl+Enter sends');
  assert.equal(posts.length,1);
  await page.context().close();
  page=await open({viewport:{width:1280,height:900}});
  await page.evaluate(i=>{const f=findThread(i);return openThread(f.project,f.thread)},id(IDLE));await page.waitForSelector('[data-message-id="a1"]');
  assert.equal(await hint(page),'Enter 发送，Shift+Enter 换行。','a computer keeps Enter to send');
  assert.deepEqual(await typeAndPress(page,'Enter'),{posts:1,draft:''},'and Enter sends there');
  await page.context().close();
  page=await open({viewport:{width:1024,height:768},isMobile:true,hasTouch:true},{...cliListing(),desktop_ui:true});
  await page.evaluate(i=>{const f=findThread(i);return openThread(f.project,f.thread)},id(IDLE));await page.waitForSelector('[data-message-id="a1"]');
  assert.match(await hint(page),/^可以用手机输入法的语音输入/,'the desktop workspace keeps its hint');
  await page.context().close();

  // 9. A long session title wraps to a second line in the conversation's header instead of being cut at one; past two
  // lines it ends in "…". The header grows to hold it, above the history.
  const header=page=>page.evaluate(()=>{const title=document.getElementById('threadTitle'),line=parseFloat(getComputedStyle(title).lineHeight)||parseFloat(getComputedStyle(title).fontSize)*1.3,head=document.querySelector('.chat-head').getBoundingClientRect(),history=document.getElementById('history').getBoundingClientRect(),subtitle=document.getElementById('threadProject').getBoundingClientRect();
   return {lines:Math.round(title.clientHeight/line),cut:title.scrollHeight>title.clientHeight+1||title.scrollWidth>title.clientWidth+1,fits:subtitle.bottom<=head.bottom&&head.bottom<=history.top+0.5}});
  // The title is changed in the listing too: the page's list refreshes (every few seconds since f767534) put the listing's back.
  for(const [options,lines] of [[phone,2],[{viewport:{width:1280,height:900}},1]]){
   const listing=cliListing();page=await open(options,listing);await openRunning(page);
   // A refresh answered before the change may still land after it: set the title again until no load is pending and it stayed.
   const retitle=async title=>{listing.projects[0].threads[0].title=title;
    for(let tries=0;tries<20;tries++){
     await page.evaluate(title=>{findThread(selectedThread.id).thread.title=title;document.getElementById('threadTitle').textContent=title},title);
     await page.waitForFunction(()=>!projectBusy);await frames(page);
     if(await page.evaluate(title=>document.getElementById('threadTitle').textContent===title,title))return;
    }
    assert.fail('the title kept being put back');};
   // A title that needs two lines on a phone beside 返回 and 最近, and one line on a computer.
   await retitle('修复 iPhone 上加载更早消息时画面跳动');
   assert.deepEqual(await header(page),{lines,cut:false,fits:true},`at ${options.viewport.width}px the title shows in full on ${lines} line(s)`);
   await retitle('一个非常长的会话标题'.repeat(12));
   assert.deepEqual(await header(page),{lines:2,cut:true,fits:true},`at ${options.viewport.width}px a longer title stops at two lines`);
   await page.context().close();
  }
  page=await open(phone,{...cliListing(),desktop_ui:true});await openRunning(page);
  assert.equal((await header(page)).lines,1,'the desktop workspace keeps its one-line title');
  await page.context().close();

  assert.deepEqual(errors,[]);
  console.log('PASS: CLI workspace on a computer: the admin\'s widescreen list width; a tool that is out says 待登录/未接入 on its button; 回到最新 sits above the composer; no sticky hover after a tap; a failed quota read shows and is retried on open; a sideways phone gets the phone layout; a touch tablet\'s hint says Ctrl/⌘+Enter; a long title takes two lines');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
