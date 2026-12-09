const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Archived project groups wait in a collapsed "已归档 · N" group at the bottom of the sidebar; every other
// group is listed. The archive is kept by the cloud and comes back with the project list. A right-click menu
// (desktop) or a left swipe (phone) archives a group at once, and a failed request puts it back. The CLI workspace also shows a
// 归档 / 取消归档 button on a row under the mouse or on keyboard focus, as the phone's swipe does.
const now=Math.floor(Date.now()/1000);
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const range=(from,to)=>Array.from({length:to-from+1},(_,k)=>from+k);
// Project i has one idle task, last active i hours ago, so P1 is the most recent.
const project=(i,provider,n=i)=>({id:(provider?provider+'-':'')+'p'+i,name:'P'+i,...(provider?{provider,root:'/home/u/p'+i}:{}),
 threads:[{id:id(n),title:(provider==='codex'?'Codex ':'Task ')+i,status:{type:'idle'},updated_at:now-i*3600,...(provider?{provider}:{})}]});
// Codex Desktop keys a group by project id. A CLI workspace keys it by folder, shared by every tool that ran there:
// Claude has P1–P8, Codex has P2 and P3.
const backends={
 codex:{key:i=>'p'+i,listing:()=>({projects:range(1,8).map(i=>project(i))})},
 multi:{key:i=>'folder:/home/u/p'+i,listing:()=>({provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true}],
  projects:[...range(1,8).map(i=>project(i,'claude')),...[2,3].map(i=>project(i,'codex',20+i))]})}
};

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
 try{for(const kind of Object.keys(backends)){await sidebar(browser,kind);await actions(browser,kind)}await twoMachines(browser)}finally{await browser.close()}
 console.log('PASS: archived groups fold at the bottom for codex and multi, no automatic folding, cloud list and cache drive the first paint, fold state is the user\'s; right-click menu, left swipe and the CLI rows\' hover/keyboard 归档 button archive and unarchive, failures roll back, pending changes survive refreshes; each machine keeps its own archived groups');
})().catch(error=>{console.error(error);process.exit(1)});

// A mocked cloud: the project list carries the archive, and POST /api/codex/archive changes it unless told to fail.
// While hold is set, each archive request waits until the test releases it with mock.held.shift()().
function backend(browser,kind){
 const mock={listing:backends[kind].listing(),cloud:[],offline:false,listHits:0,holdList:null,posts:[],failPost:false,hold:false,held:[]};
 const errors=[];
 const openPage=async options=>{
  const page=await browser.newPage(options);page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};if(!localStorage.getItem('workanywhere-provider'))localStorage.setItem('workanywhere-provider','claude')});
  await page.route('**/*',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   if(path==='/api/codex/projects'){
    mock.listHits++;if(mock.holdList)await mock.holdList;
    return mock.offline?route.fulfill({status:503,json:{error:'本机 Codex 未连接',online:false,archived_projects:[...mock.cloud]}})
     :route.fulfill({json:{...mock.listing,archived_projects:[...mock.cloud]}});
   }
   if(path==='/api/codex/archive'){
    const body=route.request().postDataJSON();mock.posts.push(body);if(mock.hold)await new Promise(resolve=>mock.held.push(resolve));
    if(mock.failPost)return route.fulfill({status:500,json:{error:'写入失败'}});
    mock.cloud=[...mock.cloud.filter(k=>k!==body.project),...(body.archived?[body.project]:[])];
    return route.fulfill({json:{archived_projects:[...mock.cloud]}});
   }
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  return page;
 };
 return {mock,errors,openPage};
}
function helpers(page,mock){
 const named=scope=>name=>page.locator(scope+'details.project').filter({has:page.locator('.project-name',{hasText:new RegExp('^'+name+'$')})});
 const group=named('');
 return {
  group,row:name=>group(name).locator('> summary'),groupIn:named('#archivedProjects '),
  topNames:()=>page.locator('#projects > details.project > summary .project-name').allTextContents(),
  archivedNames:()=>page.locator('#archivedProjects details.project > summary .project-name').allTextContents(),
  fold:()=>page.locator('#archivedProjects'),
  foldLabel:()=>page.locator('#archivedProjects > summary').innerText(),
  foldOpen:()=>page.locator('#archivedProjects').evaluate(e=>e.open),
  // Scrolling the list closes the project menu. The list is shorter since the admin's 近期会话 section and home quick-chat box
  // (4e23f77), so a row may need scrolling into view: do that and let its scroll event pass before the right-click.
  rightClick:async target=>{await target.scrollIntoViewIfNeeded();await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));await target.click({button:'right'})},
  // Ask the page to reload the list, wait for the request, then let the redraw settle.
  sync:async()=>{const before=mock.listHits;await page.evaluate(()=>queueSync({projects:true}));for(let k=0;k<200&&mock.listHits<=before;k++)await page.waitForTimeout(10);await page.waitForTimeout(200)},
 };
}

async function sidebar(browser,kind){
 const {key}=backends[kind],{mock,errors,openPage}=backend(browser,kind),label=kind+': ';
 let page=await openPage({viewport:{width:1280,height:900}});
 const {topNames,archivedNames,fold,foldLabel,foldOpen,groupIn,sync}=helpers(page,mock);

 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.deepEqual(await topNames(),['P1','P2','P3','P4','P5','P6','P7','P8'],label+'with nothing archived every group is listed');
 assert.equal(await page.locator('#olderProjects').count(),0,label+'no automatic folding');
 assert.equal(await fold().count(),0,label+'no archived group without archived projects');

 mock.cloud=[key(7),key(3)];await sync();
 assert.deepEqual(await topNames(),['P1','P2','P4','P5','P6','P8'],label+'archived groups leave the list');
 assert.equal(await foldLabel(),'已归档 · 2');
 assert.deepEqual(await archivedNames(),['P3','P7'],label+'most recent first inside the archived group');
 assert.equal(await foldOpen(),false,label+'the archived group starts collapsed');
 assert.equal(await page.locator('#projects > details.project-fold').last().getAttribute('id'),'archivedProjects','it is the last item');

 mock.listing.projects.find(p=>p.name==='P7').threads[0].updated_at=now;await sync();
 assert.deepEqual((await archivedNames()).sort(),['P3','P7'],label+'new activity does not take a project out of the archive');

 await page.locator('#archivedProjects > summary').click();
 assert.equal(await foldOpen(),true);
 await groupIn('P3').locator('summary').click();
 assert.deepEqual(await groupIn('P3').locator('.thread-title').allTextContents(),['Task 3'],label+'an archived project opens as usual');
 mock.listing.projects[0].threads[0].title='Task 1 renamed';await sync();
 await page.waitForFunction(()=>projects.some(p=>p.threads.some(t=>t.title==='Task 1 renamed')));
 assert.equal(await foldOpen(),true,label+'the archived group stays open after a list update');
 assert.equal(await groupIn('P3').evaluate(e=>e.open),true,label+'so does a project opened inside it');

 Object.assign(mock.listing.projects.find(p=>p.name==='P7').threads[0],{status:{type:'active'},runtime_phase:'running'});await sync();
 assert.deepEqual(await page.locator('#runningTasks .thread-title').allTextContents(),['Task 7'],label+'a running task of an archived project shows under 正在运行');
 assert.equal(await foldLabel(),'已归档 · 1','P7 has no task left to list, so its group drops out of the count');

 await page.fill('#sessionSearch','Task 3');
 assert.deepEqual(await page.locator('#searchResults .thread-title').allTextContents(),['Task 3'],label+'search reaches archived projects');
 assert.equal(await fold().count(),0,label+'search results replace the groups');
 await page.fill('#sessionSearch','');
 assert.equal(await foldOpen(),true,label+'clearing the search brings the archived group back as it was');

 await page.locator('#archivedProjects > summary').click();
 await page.locator('#runningTasks .thread').filter({hasText:'Task 7'}).click();
 await page.waitForFunction(()=>selectedThread?.title==='Task 7');
 assert.equal(await foldOpen(),false,label+'opening a session of an archived project does not expand the archived group');

 if(kind==='multi'){
  // The archive is per folder: P3 is archived for Codex too.
  await page.locator('#providerSwitch [data-provider="codex"]').click();
  assert.deepEqual(await topNames(),['P2'],label+'Codex lists its unarchived folder');
  assert.deepEqual(await archivedNames(),['P3'],label+'the folder archived under Claude is archived under Codex');
  await page.locator('#providerSwitch [data-provider="claude"]').click();
 }

 // The computer goes offline: the cloud still answers with the archive.
 mock.offline=true;mock.cloud=[key(3),key(5)];await page.evaluate(()=>loadProjects(false));
 await page.waitForFunction(()=>document.querySelector('#archivedProjects > summary')?.textContent==='已归档 · 2');
 assert.deepEqual(await archivedNames(),['P3','P5'],label+'an offline answer still updates the archive');
 mock.offline=false;mock.cloud=[key(3)];await page.evaluate(()=>loadProjects(false));
 await page.waitForFunction(()=>document.querySelector('#archivedProjects > summary')?.textContent==='已归档 · 1');

 // The cached list carries the archive: the first paint, before the list answers, already folds P3.
 await page.locator('#archivedProjects > summary').click();
 let release;mock.holdList=new Promise(resolve=>{release=resolve});
 await page.reload();await page.waitForSelector('#archivedProjects');
 assert.deepEqual(await archivedNames(),['P3'],label+'the first paint has the cached archive');
 assert.equal(await foldOpen(),false,label+'a reload starts with the archived group collapsed');
 mock.holdList=null;release();
 await page.close();

 // Phones: the archived group is a full touch target.
 page=await openPage({viewport:{width:390,height:844},isMobile:true});
 await page.goto('http://workanywhere.test/');await page.waitForSelector('#archivedProjects > summary');
 assert((await page.locator('#archivedProjects > summary').boundingBox()).height>=44,label+'the archived group is at least 44px tall on phones');
 await page.close();

 assert.deepEqual(errors,[]);
}

async function actions(browser,kind){
 const {key}=backends[kind],{mock,errors,openPage}=backend(browser,kind),label=kind+': ';
 mock.cloud=[key(8)];
 let page=await openPage({viewport:{width:1280,height:900}});
 let {group,row,topNames,archivedNames,foldOpen,sync,rightClick}=helpers(page,mock);
 const menu=page.locator('#projectMenu'),item=page.locator('#projectMenu [role="menuitem"]'),failure=page.locator('#archiveFailure');
 const focusedKey=()=>page.evaluate(()=>document.activeElement?.tagName==='SUMMARY'?document.activeElement.parentElement.dataset.projectId:null);
 const settled=()=>page.waitForFunction(()=>!pendingArchive.size);
 await page.goto('http://workanywhere.test/');await page.waitForSelector('#archivedProjects');

 // Desktop: right-click a project row.
 await rightClick(row('P2'));
 assert(await menu.isVisible(),label+'right-click opens the project menu');
 assert.equal(await item.innerText(),'归档项目');
 assert(await item.evaluate(e=>e.offsetHeight)>=40,label+'menu item at least 40px tall');
 await item.click();
 assert.equal(await menu.isVisible(),false,label+'the menu closes after the action');
 assert.deepEqual(await topNames(),['P1','P3','P4','P5','P6','P7'],label+'P2 leaves the list at once');
 assert.deepEqual(await archivedNames(),['P2','P8']);
 assert.equal(await foldOpen(),false,label+'archiving does not open the archived group');
 await settled();
 assert.deepEqual(mock.posts,[{project:key(2),archived:true}],label+'the request names the group');
 assert.deepEqual(mock.cloud,[key(8),key(2)]);
 assert.equal(await page.evaluate(()=>JSON.parse(localStorage.getItem('workanywhere-swr-projects')).archived_projects.sort().join()),[key(2),key(8)].sort().join(),label+'the cache follows');

 await page.locator('#archivedProjects > summary').click();
 await rightClick(row('P2'));
 assert.equal(await item.innerText(),'取消归档',label+'an archived row offers to unarchive');
 await page.keyboard.press('Escape');
 assert.equal(await menu.isVisible(),false,label+'Esc closes the menu');
 assert.equal(await focusedKey(),key(2),label+'and gives focus back to the row');
 await rightClick(row('P2'));
 await page.mouse.click(900,450);
 assert.equal(await menu.isVisible(),false,label+'a click elsewhere closes the menu');
 await rightClick(row('P2'));
 await page.evaluate(()=>$('projects').dispatchEvent(new Event('scroll')));
 assert.equal(await menu.isVisible(),false,label+'scrolling the list closes the menu');
 await rightClick(row('P2'));
 await page.evaluate(()=>window.dispatchEvent(new Event('blur')));
 assert.equal(await menu.isVisible(),false,label+'leaving the window closes the menu');
 assert.equal(mock.posts.length,1,label+'closing the menu sends nothing');

 await rightClick(row('P2'));await item.click();
 assert.deepEqual(await topNames(),['P1','P2','P3','P4','P5','P6','P7'],label+'unarchived P2 is listed again');
 await settled();
 assert.deepEqual(mock.posts[1],{project:key(2),archived:false});

 // Keyboard: Shift+F10 opens the menu under the focused row, with focus on its item.
 await row('P1').focus();await page.keyboard.press('Shift+F10');
 assert(await menu.isVisible(),label+'Shift+F10 opens the menu');
 const rowBox=await row('P1').boundingBox(),menuBox=await menu.boundingBox();
 assert(menuBox.y>=rowBox.y+rowBox.height-1,label+'below the row');
 assert.equal(await page.evaluate(()=>document.activeElement.getAttribute('role')),'menuitem');
 await page.keyboard.press('Enter');
 await settled();
 assert.deepEqual(await archivedNames(),['P1','P8'],label+'Enter archives');
 assert.equal(await focusedKey(),key(1),label+'focus follows the row into the open archived group');
 await rightClick(row('P1'));await item.click();await settled();

 // At the window's right and bottom edges the menu opens leftward and upward.
 await page.evaluate(()=>{const head=document.querySelector('#projects details.project > summary');head.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true,button:2,clientX:innerWidth-4,clientY:innerHeight-4}))});
 // Measure where the menu settles: it slides up 6px as it opens.
 await menu.evaluate(node=>Promise.all(node.getAnimations().map(animation=>animation.finished)));
 const edge=await menu.boundingBox(),size=page.viewportSize();
 assert(edge.x+edge.width<=size.width-3&&edge.y+edge.height<=size.height-3,label+'the menu opens up and to the left of the pointer, inside the window');
 await page.keyboard.press('Escape');

 // A failed request puts the group back and says so for five seconds.
 mock.failPost=true;
 await rightClick(row('P8'));await item.click();
 await settled();
 assert.deepEqual(await archivedNames(),['P8'],label+'a failed unarchive leaves P8 archived');
 assert.equal(await failure.innerText(),'取消归档失败，请重试');
 mock.hold=true;
 await rightClick(row('P3'));await item.click();
 assert.deepEqual(await archivedNames(),['P3','P8'],label+'archived at once');
 mock.hold=false;mock.held.shift()();await settled();
 assert.deepEqual(await topNames(),['P1','P2','P3','P4','P5','P6','P7'],label+'a failed archive puts P3 back');
 assert.equal(await failure.innerText(),'归档失败，请重试');
 const shown=Date.now();await failure.waitFor({state:'hidden',timeout:7000});
 assert(Date.now()-shown>4000,label+'the notice stays about five seconds');
 assert.deepEqual(mock.cloud,[key(8)]);
 mock.failPost=false;

 // While a request is on its way, a refresh with the old list does not undo the change, either way.
 mock.hold=true;
 await rightClick(row('P4'));await item.click();
 await page.waitForFunction(()=>pendingArchive.size===1);
 await sync();
 assert.deepEqual(await archivedNames(),['P4','P8'],label+'a refresh with the old list keeps P4 archived');
 mock.held.shift()();await settled();await page.waitForTimeout(100);
 assert.deepEqual(await archivedNames(),['P4','P8']);
 assert.deepEqual(mock.cloud,[key(8),key(4)]);
 await rightClick(row('P4'));await item.click();
 await page.waitForFunction(()=>pendingArchive.size===1);
 await sync();
 assert.deepEqual(await archivedNames(),['P8'],label+'a refresh with the old list keeps P4 unarchived');
 mock.held.shift()();await settled();
 assert.deepEqual(mock.cloud,[key(8)]);
 // Two quick changes to one group: the answer to the first does not undo the second.
 await rightClick(row('P5'));await item.click();
 await rightClick(row('P5'));await item.click();
 for(let k=0;k<200&&mock.held.length<2;k++)await page.waitForTimeout(10);
 assert.equal(mock.held.length,2,label+'both requests are on their way');
 mock.held.shift()();await page.waitForTimeout(200);
 assert.deepEqual(await archivedNames(),['P8'],label+'the first answer leaves P5 as the user last set it');
 mock.hold=false;mock.held.shift()();await settled();
 assert.deepEqual(await archivedNames(),['P8']);
 assert.deepEqual(mock.cloud,[key(8)]);
 // Another device undoes a change made here: the next refresh shows it.
 await rightClick(row('P6'));await item.click();await settled();
 mock.cloud=[key(8)];await sync();
 assert.deepEqual(await archivedNames(),['P8'],label+'a change from another device shows on the next refresh');

 const rowButton=name=>row(name).locator('.project-archive');
 if(kind!=='multi')assert.equal(await page.locator('.project-archive').count(),0,label+'the desktop workspace has no 归档 button on its rows');
 if(kind==='multi'){
  // The CLI workspace with a mouse: hovering a row shows 归档 (取消归档 in 已归档) in place of its time, as the phone's slide does.
  // Out of sight is a 1px clipped box (it stays in the Tab order), so "shown" means wider than that.
  const shown=name=>rowButton(name).evaluate(e=>e.getBoundingClientRect().width>2);
  assert.equal(await shown('P2'),false,label+'the 归档 button waits for the pointer');
  await row('P2').hover();
  assert.equal(await rowButton('P2').innerText(),'归档',label+'hovering a row shows 归档');
  assert.equal(await row('P2').locator('.project-time').isVisible(),false,label+'in place of the row\'s time');
  assert.equal(await shown('P3'),false,label+'only on the hovered row');
  const spot=await rowButton('P2').boundingBox(),x=spot.x+spot.width/2,y=spot.y+spot.height/2;
  await page.mouse.click(x,y);await page.mouse.click(x,y);
  await settled();
  assert.deepEqual(await archivedNames(),['P2','P8'],label+'归档 archives the row at once');
  assert.deepEqual(await topNames(),['P1','P3','P4','P5','P6','P7'],label+'a quick second click does not archive the row that moved under the pointer');
  assert.deepEqual(mock.posts.at(-1),{project:key(2),archived:true});
  assert.equal(await group('P2').evaluate(e=>e.open),false,label+'the button does not open the project');
  await row('P2').hover();
  assert.equal(await rowButton('P2').innerText(),'取消归档',label+'an archived row offers 取消归档');
  await page.waitForTimeout(500);await rowButton('P2').click();await settled();
  assert.deepEqual(await topNames(),['P1','P2','P3','P4','P5','P6','P7'],label+'取消归档 lists it again');
  assert.deepEqual(mock.posts.at(-1),{project:key(2),archived:false});
  // Keyboard: Tab goes from a row to its button, which shows while it has focus; Enter archives and focus follows the row.
  await page.mouse.move(900,450);
  await row('P1').focus();await page.keyboard.press('Shift+Tab');await page.keyboard.press('Tab');
  assert.equal(await focusedKey(),key(1));
  assert.equal(await shown('P1'),false,label+'a focused row alone keeps its button out of sight');
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(()=>document.activeElement.className),'project-archive',label+'Tab reaches the button');
  assert.equal(await shown('P1'),true,label+'which shows while it has keyboard focus');
  assert.equal(await row('P1').locator('.project-time').isVisible(),false);
  await page.keyboard.press('Enter');await settled();
  assert.deepEqual(await archivedNames(),['P1','P8'],label+'Enter on it archives');
  assert.equal(await focusedKey(),key(1),label+'focus follows the row into the open archived group');
  await page.waitForTimeout(500);await page.keyboard.press('Tab');
  assert.equal(await rowButton('P1').innerText(),'取消归档');
  await page.keyboard.press('Enter');await settled();
  assert.deepEqual(await archivedNames(),['P8'],label+'and 取消归档 the same way');
  // A folder archived under Claude is archived under Codex too.
  await rightClick(row('P2'));await item.click();await settled();
  assert.deepEqual(mock.posts.at(-1),{project:'folder:/home/u/p2',archived:true});
  await page.locator('#providerSwitch [data-provider="codex"]').click();
  assert.deepEqual(await topNames(),['P3'],label+'Codex lists only its unarchived folder');
  assert.deepEqual(await archivedNames(),['P2'],label+'the folder archived under Claude stays archived under Codex');
  await page.locator('#providerSwitch [data-provider="claude"]').click();
  await rightClick(row('P2'));await item.click();await settled();
 }

 // Search results and session cards have no archive menu.
 await page.fill('#sessionSearch','Task');
 await rightClick(page.locator('#searchResults .thread').first());
 assert.equal(await menu.isVisible(),false,label+'no menu on search results');
 await page.keyboard.press('Escape');await page.fill('#sessionSearch','');
 await page.close();

 // Phones: slide a row left to uncover its button.
 page=await openPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
 ({group,row,topNames,archivedNames,foldOpen,sync,rightClick}=helpers(page,mock));
 await page.goto('http://workanywhere.test/');await page.waitForSelector('#archivedProjects');
 const cdp=await page.context().newCDPSession(page);
 const touch=(type,x,y)=>cdp.send('Input.dispatchTouchEvent',{type,touchPoints:type==='touchEnd'?[]:[{x,y}]});
 // Touches go to screen points: bring the target into the list's view first (the list is shorter since 4e23f77) and let the
 // scroll pass, as a thumb would. Already in view, nothing scrolls, so an open row stays open.
 const into=async locator=>{await locator.scrollIntoViewIfNeeded();await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));await page.waitForTimeout(50)};
 const drag=async(name,dx,dy=0)=>{await into(row(name));const box=await row(name).boundingBox(),x=box.x+box.width-40,y=box.y+box.height/2;await touch('touchStart',x,y);for(let k=1;k<=8;k++){await touch('touchMove',x+dx*k/8,y+dy*k/8);await page.waitForTimeout(16)}await touch('touchEnd');await page.waitForTimeout(260)};
 const tap=async locator=>{await into(locator);const box=await locator.boundingBox();await touch('touchStart',box.x+box.width/2,box.y+box.height/2);await touch('touchEnd');await page.waitForTimeout(260)};
 const button=name=>row(name).locator('.project-swipe');
 const shift=name=>row(name).evaluate(e=>new DOMMatrix(getComputedStyle(e).transform).m41);

 await drag('P2',-140);
 assert.equal(await button('P2').innerText(),'归档',label+'sliding left uncovers 归档');
 assert.equal(await shift('P2'),-88,label+'the row moves by the button width at most');
 const buttonBox=await button('P2').boundingBox(),rowBox2=await row('P2').boundingBox();
 assert(buttonBox.height>=44&&Math.abs(buttonBox.height-rowBox2.height)<1,label+'the button is as tall as the row');
 assert(buttonBox.x+buttonBox.width<=390,label+'and inside the screen');
 assert.equal(await group('P2').evaluate(e=>e.open),false,label+'a slide does not open the project');
 await tap(button('P2'));
 await settled();
 assert.deepEqual(await archivedNames(),['P2','P8'],label+'the button archives');
 assert.deepEqual(mock.posts.at(-1),{project:key(2),archived:true});

 await drag('P3',-20,60);
 assert.equal(await button('P3').count(),0,label+'a mostly vertical move is not a slide');
 await drag('P3',60);
 assert.equal(await button('P3').count(),0,label+'sliding right does nothing');
 assert.equal(await group('P3').evaluate(e=>e.open),false);
 await drag('P3',-12);
 assert.equal(await group('P3').evaluate(e=>e.open),false,label+'a short slide is not a tap either');
 await drag('P3',-30);
 assert.equal(await shift('P3'),0,label+'less than half the button springs back');

 await drag('P3',-120);
 assert.equal(await shift('P3'),-88);
 await drag('P5',-120);
 assert.equal(await shift('P3'),0,label+'sliding another row closes the open one');
 assert.equal(await shift('P5'),-88);
 await tap(row('P5').locator('.project-name'));
 assert.equal(await shift('P5'),0,label+'tapping the open row closes it');
 assert.equal(await group('P5').evaluate(e=>e.open),false,label+'without opening the project');
 assert.equal(await page.locator('.project-archive').evaluateAll(list=>list.filter(e=>e.getBoundingClientRect().width>2).length),0,label+'a tapped row shows no hover 归档 button: phones slide');
 await drag('P5',-120);
 await tap(page.locator('#sessionSearch'));
 assert.equal(await shift('P5'),0,label+'tapping elsewhere closes the open row');
 await drag('P5',-120);
 await page.evaluate(()=>$('projects').dispatchEvent(new Event('scroll')));await page.waitForTimeout(260);
 assert.equal(await shift('P5'),0,label+'scrolling the list closes the open row');

 await tap(page.locator('#archivedProjects > summary'));
 assert.equal(await foldOpen(),true);
 await drag('P2',-120);
 assert.equal(await button('P2').innerText(),'取消归档',label+'an archived row offers to unarchive');
 await tap(button('P2'));
 await settled();
 assert.deepEqual(await archivedNames(),['P8'],label+'the button unarchives');
 assert.deepEqual(mock.posts.at(-1),{project:key(2),archived:false});
 await page.close();

 assert.deepEqual(errors,[]);
}

// One login, two machines: the archive list is shared. The first machine keys a group by its id, any other machine
// adds its own id in front ('218:folder:/home/u/x'), and each machine's sidebar only reads its own keys.
async function twoMachines(browser){
 const both=[{id:'217',label:'217'},{id:'218',label:'218'}];
 const folder=(name,n)=>({id:'claude-'+name,name,provider:'claude',root:'/home/u/'+name,threads:[{id:id(n),title:'Task '+name+n,provider:'claude',status:{type:'idle'},updated_at:now-n*3600}]});
 const lists={'217':[folder('x',1),folder('y',2)],'218':[folder('x',3),folder('y',4),folder('z',5)]};
 const mock={cloud:[],posts:[],hold:false,held:[],listHits:0},errors=[];
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const url=new URL(route.request().url()),path=url.pathname,machine=url.searchParams.get('machine');
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects'){mock.listHits++;return route.fulfill({json:{provider:'multi',providers:[{id:'claude',name:'Claude Code',ready:true}],machines:both,machine:machine||'217',projects:lists[machine||'217'],archived_projects:[...mock.cloud]}}).catch(()=>{})}
  if(path==='/api/codex/archive'){
   const body=route.request().postDataJSON();mock.posts.push({...body,machine});if(mock.hold)await new Promise(resolve=>mock.held.push(resolve));
   mock.cloud=[...mock.cloud.filter(k=>k!==body.project),...(body.archived?[body.project]:[])];
   return route.fulfill({json:{archived_projects:[...mock.cloud]}}).catch(()=>{});
  }
  if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'}]}});
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{}});
 });
 const {row,topNames,archivedNames,rightClick}=helpers(page,mock),item=page.locator('#projectMenu [role="menuitem"]');
 const settled=()=>page.waitForFunction(()=>!pendingArchive.size);
 const switchTo=async name=>{await page.locator('#machineSwitch button[data-machine="'+name+'"]').click();await page.waitForFunction(name=>document.querySelector('#connection').textContent===name+' 已连接',name);await page.waitForTimeout(150)};
 const archive=async name=>{await rightClick(row(name));await item.click();await settled()};
 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 已连接');
 assert.deepEqual(await topNames(),['x','y']);

 await switchTo('218');
 assert.deepEqual(await topNames(),['x','y','z']);
 await archive('x');
 assert.deepEqual(mock.posts.at(-1),{project:'218:folder:/home/u/x',archived:true,machine:'218'},'another machine puts its id in front of the group id');
 assert.deepEqual([await topNames(),await archivedNames()],[['y','z'],['x']]);

 await switchTo('217');
 assert.deepEqual(await topNames(),['x','y'],'the first machine does not read 218\'s keys');
 assert.equal(await page.locator('#archivedProjects').count(),0);
 await archive('y');
 assert.deepEqual(mock.posts.at(-1),{project:'folder:/home/u/y',archived:true,machine:'217'},'the first machine keeps the group id');
 assert.deepEqual([await topNames(),await archivedNames()],[['x'],['y']]);

 await switchTo('218');
 assert.deepEqual([await topNames(),await archivedNames()],[['y','z'],['x']],'217\'s key leaves 218\'s folder of the same name alone');

 // An archive answered after the page left its machine still lands in the shared list.
 mock.hold=true;
 await rightClick(row('z'));await item.click();
 for(let k=0;k<200&&!mock.held.length;k++)await page.waitForTimeout(10);
 await switchTo('217');
 assert.deepEqual([await topNames(),await archivedNames()],[['x'],['y']]);
 mock.hold=false;mock.held.shift()();await settled();await page.waitForTimeout(150);
 assert.deepEqual(mock.posts.at(-1),{project:'218:folder:/home/u/z',archived:true,machine:'218'});
 assert.deepEqual([await topNames(),await archivedNames()],[['x'],['y']],'the late answer does not change 217');
 await switchTo('218');
 assert.deepEqual([await topNames(),await archivedNames()],[['y'],['x','z']],'and 218 shows it');

 // Unarchive on 218 and reload: each machine's first paint comes from its own cache.
 await page.locator('#archivedProjects > summary').click();
 await archive('x');
 assert.deepEqual(mock.posts.at(-1),{project:'218:folder:/home/u/x',archived:false,machine:'218'});
 await page.reload();await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 assert.deepEqual([await topNames(),await archivedNames()],[['x','y'],['z']]);
 await switchTo('217');
 assert.deepEqual([await topNames(),await archivedNames()],[['x'],['y']]);
 await page.close();
 assert.deepEqual(errors,[]);
}
