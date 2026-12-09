const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// Session cards show when each session was last active, projects are ordered by recent use,
// long projects show their newest sessions first, and the search box filters sessions. Above the projects, the admin's
// 近期会话 section (4e23f77, 2026-12-08) lists the five latest sessions that are neither running nor unread; they stay in
// their projects too.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:900},timezoneId:'Asia/Shanghai'});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const now=Date.parse('2026-12-04T15:00:00+08:00')/1000,minute=60,hour=3600,day=86400;
 await page.clock.setFixedTime(new Date(now*1000));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 let n=0;const thread=(title,ago,extra={})=>({id:String(++n).padStart(8,'0')+'-0000-0000-0000-000000000000',title,updated_at:now-ago,status:{type:'idle'},...extra});
 const listing={projects:[
  {id:'alpha',name:'Alpha',threads:[thread('Alpha last year',now-Date.parse('2025-11-01T12:00:00+08:00')/1000),thread('Alpha old',100*day)]},
  {id:'beta',name:'Beta',threads:[thread('Beta three days',3*day),thread('Beta five',5*minute),thread('Beta archived · 已归档',4*day),thread('Beta fresh',20),
   thread('Beta yesterday',20*hour),thread('Beta hours',2*hour),thread('Beta running',minute,{status:{type:'active'},runtime_phase:'running'})]},
  {id:'gamma',name:'Gamma',threads:Array.from({length:12},(_,i)=>thread('Gamma '+(i+1),(11+i)*day))},
  {id:'delta',name:'Delta',threads:Array.from({length:10},(_,i)=>thread('Delta '+(i+1),(31+i)*day))}]};
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/projects')return route.fulfill({json:listing});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{}});
 });
 const group=name=>page.locator('details.project').filter({has:page.locator('.project-name',{hasText:new RegExp('^'+name+'$')})});
 const texts=(locator,selector)=>locator.locator(selector).allTextContents();

 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.deepEqual(await page.locator('.project-name').allTextContents(),['Beta','Gamma','Delta','Alpha'],'projects are ordered by their latest activity');
 assert.deepEqual(await texts(group('Beta'),'.project-time'),['刚刚']);assert.deepEqual(await texts(group('Beta'),'.project-count'),['6']);
 for(const name of ['Beta','Gamma','Alpha'])await group(name).locator('summary').click();
 assert.equal(await page.locator('#recentTasks .activity-heading').innerText(),'近期会话 · 5');
 assert.deepEqual(await texts(page.locator('#recentTasks'),'.thread-title'),['Beta fresh','Beta five','Beta hours','Beta yesterday','Beta three days'],'the five latest idle sessions, newest first');
 assert.deepEqual(await texts(page.locator('#recentTasks'),'.thread-time'),['刚刚','5 分钟前','2 小时前','昨天','3 天前']);
 assert.deepEqual(await texts(group('Beta'),'.thread-title'),['Beta fresh','Beta five','Beta hours','Beta yesterday','Beta three days','Beta archived'],'newest sessions first');
 assert.deepEqual(await texts(group('Beta'),'.thread-time'),['刚刚','5 分钟前','2 小时前','昨天','3 天前','4 天前']);
 assert.deepEqual(await texts(group('Alpha'),'.thread-time'),['8月26日','2025年11月1日']);
 assert.deepEqual(await texts(group('Beta'),'.thread.archived .thread-archived'),['已归档']);
 assert.equal(await group('Beta').getByRole('button',{name:'Beta five',exact:true}).count(),1,'an idle card is named by its title');
 assert.equal(await page.getByRole('button',{name:'Beta running，运行中',exact:true}).count(),1,'a running card states it is running');
 assert.deepEqual(await texts(page.locator('#runningTasks'),'.thread-time'),['1 分钟前']);

 assert.equal(await group('Gamma').locator('.thread').count(),8,'a long project shows its newest sessions first');
 assert.equal(await group('Gamma').locator('.show-more').innerText(),'显示其余 4 个会话');
 await group('Gamma').locator('.show-more').click();
 assert.equal(await group('Gamma').locator('.thread').count(),12);assert.equal(await group('Gamma').locator('.show-more').count(),0);
 await page.evaluate(()=>renderSidebar());
 assert.equal(await group('Gamma').locator('.thread').count(),12,'an expanded project stays expanded after the list is redrawn');

 const search=page.locator('#sessionSearch');
 await search.fill('gamma 1');
 assert.deepEqual(await texts(page.locator('#searchResults'),'.thread-title'),['Gamma 1','Gamma 10','Gamma 11','Gamma 12']);
 assert.equal(await page.locator('#searchResults .activity-heading').innerText(),'搜索结果 · 4');
 assert.equal(await page.locator('details.project').count(),0);assert.equal(await page.locator('#runningTasks').count(),0);assert.equal(await page.locator('#recentTasks').count(),0);
 await search.fill('ALPHA');
 assert.deepEqual(await texts(page.locator('#searchResults'),'.thread-title'),['Alpha old','Alpha last year'],'a project name match lists its sessions');
 await search.fill('zzz');
 assert.equal(await page.locator('.search-empty').innerText(),'没有找到匹配的会话');
 await search.press('Escape');
 assert.equal(await search.inputValue(),'');
 assert.equal(await group('Gamma').locator('.thread').count(),12,'groups return as they were after the search is cleared');
 assert.equal(await group('Beta').evaluate(e=>e.open),true);assert.equal(await group('Delta').evaluate(e=>e.open),false);

 await search.fill('delta 10');await page.locator('#searchResults .thread').click();
 await search.press('Escape');
 assert.equal(await group('Delta').evaluate(e=>e.open),false,'opening a session does not expand its project');
 await group('Delta').locator('summary').click();
 assert.deepEqual(await texts(group('Delta'),'.thread.active .thread-title'),['Delta 10'],'the open session is listed even past the first eight');
 assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
