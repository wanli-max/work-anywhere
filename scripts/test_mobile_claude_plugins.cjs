// Actual isolated API -> relay -> bridge -> Claude catalog adapter.
// CLI JSON is synthetic; no native model prompts or installation commands.
const {spawn}=require('node:child_process'),readline=require('node:readline'),assert=require('node:assert/strict'),fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_claude_plugins.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let browser,stderr='';const waiting=[],buffer=[];child.stderr.on('data',d=>stderr+=d);
 readline.createInterface({input:child.stdout}).on('line',line=>{const data=JSON.parse(line);waiting.length?waiting.shift()(data):buffer.push(data)});
 const next=()=>buffer.length?Promise.resolve(buffer.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);waiting.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=data=>{const pending=next();child.stdin.write(JSON.stringify(data)+'\n');return pending};
 try{
  const fixture=await next();browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});fs.mkdirSync('artifacts/claude-plugin-browser',{recursive:true});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(7000);const errors=[],requests=[],mutations=[];let capabilities=0,account='alice';
   page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/plugins/'))requests.push(r.url());if(r.url().includes('/capabilities'))capabilities++;if(r.method()==='POST'&&r.url().includes('/api/codex/'))mutations.push(r.url())});
   await page.route('**/api/preferences',route=>route.fulfill({json:{user:account,revision:1,settings:{theme:'gemini-light',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}}));
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   try{
    await page.goto('http://127.0.0.1:'+fixture.port);await page.waitForFunction(()=>accountPreferencesUser==='alice');await page.locator('.thread').filter({hasText:'hello'}).first().click();await page.locator('#reply').fill('保留 Claude 草稿');
    await page.locator('#attachmentAdd').click();assert.equal(await page.locator('#attachmentCodexModes').isVisible(),false);await page.locator('#attachmentPlugins').click();
    await page.locator('#pluginsDialogTitle').filter({hasText:'Claude Code'}).waitFor();await page.locator('.plugin-card').filter({hasText:'Enabled plugin'}).waitFor();
    assert(!await page.locator('#pluginList').innerText().then(t=>t.includes('private')));
    await page.locator('#pluginSearchInput').fill('private');await page.locator('#pluginSearchBtn').click();await page.locator('#pluginList').filter({hasText:'未找到匹配'}).waitFor();
    await page.locator('#pluginSearchInput').fill('');await page.locator('#pluginSearchBtn').click();await page.locator('.plugin-card').click();
    await page.locator('#pluginDetailBody').filter({hasText:'显式引用'}).waitFor();assert(await page.locator('#pluginUseBtn').isDisabled());
    await page.screenshot({path:'artifacts/claude-plugin-browser/detail-'+width+'.png'});
    await command({op:'components'});await page.locator('#pluginDetailBack').click();await page.locator('.plugin-card').click();
    await page.locator('[data-plugin-command="enabled:hello"]').waitFor();await page.screenshot({path:'artifacts/claude-plugin-browser/components-'+width+'.png'});await page.locator('[data-plugin-command="enabled:hello"]').click();assert.equal(await page.locator('#pluginsDialog').isVisible(),false);
    assert.equal(await page.locator('#reply').inputValue(),'/enabled:hello 保留 Claude 草稿');assert.equal(mutations.length,0,'component selection never sends');
    await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('.plugin-card').click();await page.locator('[data-plugin-command="enabled:hello"]').click();
    await page.locator('#pluginDetailBody').filter({hasText:'草稿已有指令'}).waitFor();assert.equal(await page.locator('#reply').inputValue(),'/enabled:hello 保留 Claude 草稿');assert.equal(mutations.length,0);await page.keyboard.press('Escape');
    await page.locator('#reply').fill('保留 Claude 草稿');await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('.plugin-card').click();

    await page.locator('#pluginDetailBack').click();await command({op:'fail'});await page.locator('#pluginSearchBtn').click();await page.locator('#pluginsError').filter({hasText:'读取失败'}).waitFor();
    await command({op:'restore'});await page.locator('#pluginSearchBtn').click();await page.locator('.plugin-card').waitFor();
    await page.keyboard.press('Escape');assert.equal(await page.locator('#pluginsDialog').isVisible(),false);assert.equal(await page.evaluate(()=>document.activeElement.id),'attachmentAdd');
    await command({op:'project'});await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('#pluginsDialog[open]').waitFor();await page.selectOption('#pluginSearchScope','workspace');
    await page.waitForFunction(()=>document.querySelectorAll('#pluginList .plugin-card').length===1&&document.querySelector('#pluginList').textContent.includes('Project plugin'));
    assert(!await page.locator('#pluginList').innerText().then(t=>t.includes('Enabled plugin')));await page.locator('.plugin-card').click();await page.locator('#pluginDetailBody').filter({hasText:'项目范围'}).waitFor();assert(await page.locator('#pluginUseBtn').isDisabled());
    await page.screenshot({path:'artifacts/claude-plugin-browser/project-'+width+'.png'});
    await command({op:'move_project'});await page.evaluate(()=>loadProjects(true));await page.locator('#pluginsDialog').waitFor({state:'hidden',timeout:15000});
    assert.equal(await page.locator('#reply').inputValue(),'保留 Claude 草稿');
    await command({op:'reset_project'});await page.evaluate(()=>loadProjects(true));await page.waitForFunction(root=>selectedProject?.root===root,fixture.root,{timeout:15000});await command({op:'reset_scope'});
    if(width===1280){
     await command({op:'hold'});await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();
     for(let i=0;i<30;i++){if((await command({op:'peek'})).blocked)break;await page.waitForTimeout(50)}
     assert((await command({op:'peek'})).blocked,'old real HTTP request entered the delayed CLI boundary');
     await page.keyboard.press('Escape');await command({op:'restore'});await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('.plugin-card').waitFor();
     const oldResponse=page.waitForResponse(r=>r.url().includes('/plugins/search')&&r.status()===503);await command({op:'release'});await oldResponse;
     assert.equal(await page.locator('#pluginsError').innerText(),'');assert.equal(await page.locator('.plugin-card').count(),1);assert(!await page.locator('#pluginSearchBtn').isDisabled());await page.keyboard.press('Escape');
    }
    if(width===1280){
     const legacy='**/api/codex/plugins/search?**';await page.route(legacy,route=>route.fulfill({json:{installed_count:1,plugins:[{name:'Codex-only legacy',id:'wrong',invocable:true,mention_path:'plugin://wrong'}]}}));
     await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('#pluginsError').filter({hasText:'后端身份'}).waitFor();assert.equal(await page.locator('.plugin-card').count(),0);
     await page.keyboard.press('Escape');await page.unroute(legacy);
     await page.route(legacy,route=>route.fulfill({json:{provider:'claude',context:{thread:fixture.thread,cwd:'/another-project'},plugins:[]}}));
     await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('#pluginsError').filter({hasText:'项目范围'}).waitFor();assert.equal(await page.locator('.plugin-card').count(),0);await page.keyboard.press('Escape');await page.unroute(legacy);
    }
    await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('.plugin-card').click();await page.locator('[data-plugin-command="enabled:hello"]').waitFor();
    account='bob';await page.evaluate(()=>syncAccountPreferences());
    assert.equal(await page.locator('#pluginsDialog').isVisible(),false,'account change invalidates the old component choice');
    account='alice';await page.evaluate(()=>syncAccountPreferences());let releaseDetail;
    const delayedDetail='**/api/codex/plugins/read?**';
    await page.route(delayedDetail,async route=>{const response=await route.fetch();await new Promise(resolve=>releaseDetail=resolve);await route.fulfill({response})});
    await page.locator('#attachmentAdd').click();await page.locator('#attachmentPlugins').click();await page.locator('.plugin-card').click();
    for(let i=0;!releaseDetail&&i<100;i++)await page.waitForTimeout(20);
    assert(releaseDetail,'old account detail read is actually pending');account='bob';await page.evaluate(()=>syncAccountPreferences());
    const oldDetail=page.waitForResponse(r=>r.url().includes('/plugins/read'));releaseDetail();await oldDetail;await page.waitForTimeout(100);
    assert.equal(await page.locator('#pluginsDialog').isVisible(),false,'late old-account response cannot reopen component selection');await page.unroute(delayedDetail);

    assert.equal(await page.locator('#reply').inputValue(),'保留 Claude 草稿');assert.equal(capabilities,0);assert.equal(mutations.length,0);
    assert(requests.length>=6&&requests.every(url=>new URL(url).searchParams.get('thread')===fixture.thread),'every catalog read remains bound to the selected thread');assert.deepEqual(errors,[]);
   }finally{await context.close()}
  }
  console.log('PASS Claude visible plugin directory/search/clear/no-results/detail/unavailable selection/error/retry/Esc/draft at 1280/390 through actual isolated HTTP/relay; CLI JSON synthetic, no Codex capability/catalog request or native model/installation');
 }finally{if(browser)await browser.close();if(child.exitCode===null&&child.signalCode===null){const exited=new Promise(resolve=>child.once('exit',resolve));child.stdin.end('{"op":"stop"}\n');await exited}if(child.exitCode!==0)console.error(stderr)}
})().catch(e=>{console.error(e);process.exitCode=1});
