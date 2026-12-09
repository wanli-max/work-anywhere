const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// A task listed under "运行与未读" is not listed again inside its project group,
// and opening or finishing such a task never expands a project group the user left collapsed.
const freshListing=()=>({projects:[
 {id:'p',name:'Project',threads:[
  {id:'11111111-1111-1111-1111-111111111111',title:'Running task',status:{type:'active'},runtime_phase:'running'},
  {id:'22222222-2222-2222-2222-222222222222',title:'Unread task',status:{type:'idle'}},
  {id:'33333333-3333-3333-3333-333333333333',title:'Idle task',status:{type:'idle'}}]},
 {id:'solo',name:'Solo project',threads:[
  {id:'44444444-4444-4444-4444-444444444444',title:'Only task',status:{type:'active'},runtime_phase:'running'}]},
 {id:'empty',name:'Empty project',threads:[]}]});
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 let listing=freshListing();const errors=[];
 const openPage=async options=>{
  const page=await browser.newPage(options);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
  await page.route('**/*',async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{status:'waiting'}});
  });
  return page;
 };

 let page=await openPage({viewport:{width:390,height:844},isMobile:true});
 const titles=selector=>page.locator(selector+' .thread-title').allTextContents();
 const groups=()=>page.locator('.project summary').allInnerTexts();

 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 await page.evaluate(()=>{completionUnread['22222222-2222-2222-2222-222222222222']='1';renderSidebar()});
 for(const summary of await page.locator('.project summary').all())await summary.click();
 assert.deepEqual(await titles('#runningTasks'),['Running task','Only task','Unread task'],'running sessions lead, followed by unread results');
 assert.equal(await page.locator('#runningTasks .activity-heading').innerText(),'运行与未读 · 3');
 assert.equal(await page.locator('#completedTasks').count(),0,'one combined section replaces the two old sections');
 assert.equal(await page.locator('#runningTasks .thread:not(.running) .done-dot').count(),1,'unread badge is retained');
 // A running session with an unanswered form is still one row, with both status and unread indication.
 await page.evaluate(()=>{formNotices[machineKey('form:11111111-1111-1111-1111-111111111111')]='q1';renderSidebar()});
 assert.equal(await page.locator('#runningTasks .thread[data-thread-id="11111111-1111-1111-1111-111111111111"]').count(),1);
 assert.equal(await page.locator('#runningTasks .thread.running .done-dot').count(),1);
 assert.equal(await page.locator('#runningTasks .thread.running .task-label').first().innerText(),'待回答');
 assert.equal(await page.locator('#runningTasks .activity-heading').innerText(),'运行与未读 · 3','count sessions once when both running and unread');
 await page.evaluate(()=>{delete formNotices[machineKey('form:11111111-1111-1111-1111-111111111111')];renderSidebar()});
 assert.deepEqual(await titles('.project'),['Idle task'],'project groups should hold only tasks not listed above');
 assert.deepEqual(await groups(),['Project\n1','Empty project\n0'],'a project whose every task is listed above should not show an empty group');
 assert.equal(await page.locator('#projects .thread-title').filter({hasText:/^Running task$/}).count(),1,'a running task is listed once');

 await page.evaluate(()=>{projects[0].threads[0].status={type:'idle'};projects[0].threads[0].runtime_phase='idle';renderSidebar()});
 assert.deepEqual((await titles('.project')).sort(),['Idle task','Running task'],'a finished task returns to its project group');
 assert.deepEqual(await groups(),['Project\n2','Empty project\n0']);
 await page.close();

 // Desktop: the list stays beside the conversation, so any group that springs open reflows it.
 listing=freshListing();
 page=await openPage({viewport:{width:1280,height:900}});
 const groupOpen=name=>page.locator('details.project').filter({has:page.locator('.project-name',{hasText:new RegExp('^'+name+'$')})}).evaluate(e=>e.open);
 const finish=async id=>{
  for(const project of listing.projects)for(const thread of project.threads)if(thread.id===id){thread.status={type:'idle'};thread.runtime_phase='idle';thread.updated_at=Math.floor(Date.now()/1000)}
  // The list learns the task finished first; reading the open conversation then marks it seen.
  await page.evaluate(()=>queueSync({projects:true}));
  await page.waitForFunction(id=>projects.some(p=>p.threads.some(t=>t.id===id&&t.status?.type==='idle'))&&!document.querySelector('#runningTasks .thread.running[data-thread-id="'+id+'"]'),id);
  await page.evaluate(()=>queueSync({history:true}));
  await page.waitForFunction(id=>!completionUnread[id]&&!document.querySelector('#runningTasks [data-thread-id="'+id+'"]'),id);
  await page.waitForTimeout(200);
 };
 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.equal(await groupOpen('Project'),false);

 await page.locator('#runningTasks').getByRole('button',{name:/^Running task/}).click();
 await page.waitForFunction(()=>selectedThread?.id==='11111111-1111-1111-1111-111111111111');
 assert.equal(await groupOpen('Project'),false,'opening a running task must not expand its project group');
 await finish('11111111-1111-1111-1111-111111111111');
 assert.deepEqual(await page.locator('details.project:has(.project-name:text-is("Project")) .thread-title').allTextContents(),[],'a collapsed group holds no rendered sessions');
 assert.equal(await groupOpen('Project'),false,'a task finishing must not expand its project group');

 await page.locator('#runningTasks').getByRole('button',{name:/^Only task/}).click();
 await page.waitForFunction(()=>selectedThread?.id==='44444444-4444-4444-4444-444444444444');
 await finish('44444444-4444-4444-4444-444444444444');
 assert.equal(await groupOpen('Solo project'),false,'a project that reappears once its only task finishes stays collapsed');

 // The user's own expansion is still kept across list updates.
 await page.locator('details.project:has(.project-name:text-is("Project")) summary').click();
 assert.equal(await groupOpen('Project'),true);
 listing.projects[0].threads[2].title='Idle task renamed';
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>projects[0]?.threads.some(t=>t.title==='Idle task renamed'));await page.waitForTimeout(200);
 assert.equal(await groupOpen('Project'),true,'a group the user expanded stays expanded after a list update');
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
