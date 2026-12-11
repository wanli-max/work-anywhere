const assert=require('node:assert/strict'),fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try{
  for(const provider of ['codex','claude','gemini'])for(const theme of ['gemini-dark','gemini-light','classic','orange'])for(const [width,height] of [[857,893],[390,844],[1280,900]]){
   const context=await browser.newContext({viewport:{width,height}}),page=await context.newPage(),errors=[];let posts=0;
   page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(theme=>{localStorage.setItem('workanywhere-theme',theme);window.EventSource=class extends EventTarget{close(){}}},theme);
   await page.route('**/*',async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
    if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
    if(req.method()==='POST'){posts++;return route.fulfill({json:{}})}
    if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',desktop_ui:true,image_paste:true,file_attachments:true,machine:'win',machines:[{id:'win',label:'Windows'}],providers:[{id:provider,ready:true}],projects:[{id:'p',name:'Project',root:'C:/menu-project',provider,threads:[{id:tid,title:'Menu test',provider,status:{type:'idle'},updated_at:100}]}]}});
    if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'Backend test',provider}]}});
    const plugin={id:'synthetic@local',name:'synthetic',display_name:'Synthetic plugin',short_description:'Synthetic catalog fixture',installed:true,enabled:true,invocable:provider==='codex',provider,unavailable_reason:provider==='claude'?'尚未支持显式引用 Claude 插件':'',mention_path:provider==='codex'?'plugin://local/synthetic':undefined};
    if(path==='/api/codex/plugins/search'){if(provider==='gemini')return route.fulfill({status:501,json:{error:'当前后端尚未提供插件目录接口；未读取 Codex 插件'}});const q=new URL(req.url()).searchParams.get('q');return route.fulfill(q==='fail'?{status:503,json:{error:'Synthetic plugin search failed'}}:{json:{provider,context:{thread:tid,cwd:'C:/menu-project'},installed_count:1,plugins:q==='none'?[]:[plugin]}})}
    if(path==='/api/codex/plugins/read')return route.fulfill({json:{provider,context:{thread:tid,cwd:'C:/menu-project'},plugin}});
    if(path.includes('/threads/'))return route.fulfill({json:{messages:[{id:'a',role:'assistant',text:'Earlier answer'}],next_cursor:null}});
    return route.fulfill({json:{}});
   });
   try{
    await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length);
    const header=await page.evaluate(()=>{
     const brand=document.querySelector('.brand'),actions=document.querySelector('.brand-actions'),range=document.createRange();
     range.selectNodeContents(brand);const text=range.getBoundingClientRect(),buttons=actions.getBoundingClientRect(),row=brand.parentElement.getBoundingClientRect();
     return {text:{left:text.left,right:text.right,top:text.top,bottom:text.bottom},buttons:{left:buttons.left,right:buttons.right,top:buttons.top,bottom:buttons.bottom},row:{left:row.left,right:row.right,top:row.top,bottom:row.bottom},overflow:brand.scrollWidth-brand.clientWidth};
    });
    const headerDetail=JSON.stringify({theme,width,height,header});
    assert(header.overflow<=1,'brand must contain its text: '+headerDetail);
    assert(header.text.right<=header.row.right+1,'brand text must stay inside header: '+headerDetail);
    assert(header.text.right<=header.buttons.left+1||header.text.bottom<=header.buttons.top+1||header.buttons.bottom<=header.text.top+1,'painted brand must not cover header buttons: '+headerDetail);
    for(const id of ['feishuButton','planButton','inboxButton','settingsButton']) assert(await page.locator('.brand-actions #'+id).isVisible(),id+' remains visible');
    await page.locator('.thread').filter({hasText:'Menu test'}).first().click();
    await page.fill('#reply','Draft remains in place\nSecond draft line\nThird draft line');
    const before=await page.locator('#composerWrap').boundingBox();
    await page.click('#attachmentAdd');await page.locator('#attachmentMenu').waitFor({state:'visible'});
    const geometry=await page.evaluate(()=>{const r=id=>{const b=document.getElementById(id).getBoundingClientRect();return {left:b.left,right:b.right,top:b.top,bottom:b.bottom,width:b.width,height:b.height}};return {button:r('attachmentAdd'),menu:r('attachmentMenu'),composer:r('composerWrap'),theme:document.documentElement.dataset.theme,focus:document.activeElement.id}});
    const detail=JSON.stringify({theme,width,height,before,geometry});
    assert(geometry.menu.left>=7&&geometry.menu.right<=width-7&&geometry.menu.top>=7&&geometry.menu.bottom<=height-7,'menu must stay inside viewport: '+detail);
    assert(Math.abs(geometry.menu.left-geometry.button.left)<60,'menu must open by the composer: '+detail);
    assert(Math.abs(geometry.composer.top-before.y)<2,'opening menu must not scroll the composer away: '+detail);
    assert(geometry.button.top-geometry.menu.bottom<geometry.composer.height+20&&geometry.menu.bottom<=geometry.button.bottom+10,'menu must remain near its anchor: '+detail);
    assert.equal(geometry.focus,'attachmentPhoto');
    assert.equal(await page.locator('#attachmentCodexModes').isVisible(),provider==='codex');
    assert.equal(await page.locator('#attachmentMenu [role=menuitem]').last().innerText(),'⊞ Add plugins');
    if(provider==='codex'){assert(await page.locator('#attachmentPlan').isDisabled());await page.waitForFunction(()=>!document.getElementById('attachmentPlanHint').textContent.includes('正在读取'));assert.match(await page.locator('#attachmentPlanHint').innerText(),/未提供|尚未接入/)}
    if(process.env.TEST_SCREENSHOTS&&theme==='gemini-dark'){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/attachment-menu-'+provider+'-'+width+'.png',fullPage:true})}
    await page.press('#attachmentPhoto','ArrowDown');assert.equal(await page.evaluate(()=>document.activeElement.id),'attachmentFile');await page.press('#attachmentFile','ArrowUp');assert.equal(await page.evaluate(()=>document.activeElement.id),'attachmentPhoto');
    await page.press('#attachmentPhoto','Escape');assert.equal(await page.locator('#attachmentMenu').isVisible(),false);assert.equal(await page.evaluate(()=>document.activeElement.id),'attachmentAdd');
    await page.press('#attachmentAdd','Enter');
    const chooser=page.waitForEvent('filechooser');await page.click('#attachmentFile');await (await chooser).setFiles([]);
    assert.equal(await page.locator('#attachmentMenu').isVisible(),false);assert.equal(await page.inputValue('#reply'),'Draft remains in place\nSecond draft line\nThird draft line');
    await page.click('#attachmentAdd');await page.click('#attachmentScreenshotHint');assert.equal(await page.locator('#attachmentMenu').isVisible(),true,'menu content is inside-click');
    await page.click('#threadTitle');assert.equal(await page.locator('#attachmentMenu').isVisible(),false);
    await page.click('#attachmentAdd');await page.setViewportSize({width:width+1,height});await page.locator('#attachmentMenu').waitFor({state:'hidden'});
    if(provider==='codex'){
     await page.click('#attachmentAdd');await page.click('#attachmentGoal');await page.locator('#goalDialog[open]').waitFor();await page.click('#goalCancel');
    }
    await page.click('#attachmentAdd');await page.click('#attachmentPlugins');
    if(provider!=='gemini'){
     await page.locator('#pluginsDialog[open]').waitFor();await page.locator('.plugin-card').filter({hasText:'Synthetic plugin'}).waitFor();
     await page.locator('#pluginSearchInput').fill('none');await page.locator('#pluginSearchBtn').click();await page.locator('#pluginList').filter({hasText:'未找到匹配'}).waitFor();
     await page.locator('#pluginSearchInput').fill('fail');await page.locator('#pluginSearchBtn').click();await page.locator('#pluginsError').filter({hasText:'Synthetic plugin search failed'}).waitFor();
     await page.locator('#pluginSearchInput').fill('');await page.locator('#pluginSearchBtn').click();await page.locator('.plugin-card').filter({hasText:'Synthetic plugin'}).click();if(provider==='codex'){await page.locator('#pluginUseBtn:enabled').waitFor();await page.locator('#pluginUseBtn').click();await page.locator('.mention-chip').filter({hasText:'synthetic'}).waitFor();await page.getByRole('button',{name:'移除插件 synthetic',exact:true}).click()}else{assert(await page.locator('#pluginUseBtn').isDisabled());await page.locator('#pluginsClose').click()}
     if(provider==='codex'&&theme==='gemini-dark'&&width===1280){
      await page.click('#attachmentAdd');await page.click('#attachmentPlugins');await page.locator('.plugin-card').waitFor();
      let release,entered;const hold=new Promise(r=>release=r),seen=new Promise(r=>entered=r);let delayed=false;
      const pattern='**/api/codex/plugins/search?**';
      await page.route(pattern,async route=>{if(new URL(route.request().url()).searchParams.get('q')!=='slow')return route.fallback();delayed=true;entered();await hold;return route.fulfill({json:{installed_count:1,plugins:[{name:'STALE',display_name:'STALE',id:'stale'}]}})});
      await page.fill('#pluginSearchInput','slow');await page.click('#pluginSearchBtn');await seen;
      await page.fill('#pluginSearchInput','new');await page.selectOption('#pluginSearchScope','global');await page.locator('.plugin-card').filter({hasText:'Synthetic plugin'}).waitFor();
      const settled=page.waitForResponse(r=>new URL(r.url()).searchParams.get('q')==='slow');release();await settled;assert(delayed);assert(!await page.locator('#pluginList').innerText().then(t=>t.includes('STALE')));
      await page.unroute(pattern);await page.click('#pluginsClose');assert.equal(await page.evaluate(()=>document.activeElement.id),'attachmentAdd');
     }

    }else{await page.locator('#pluginsError').filter({hasText:'尚未提供插件目录接口'}).waitFor();await page.locator('#pluginsClose').click()}
    assert.equal(await page.locator('#reply').inputValue(),'Draft remains in place\nSecond draft line\nThird draft line');
    assert.equal(posts,0);assert.deepEqual(errors,[]);
   }finally{await context.close()}
  }
  console.log('PASS: normal attachment-menu clicks, viewport/composer geometry, stable focus, keyboard, picker cancel and outside/resize dismissal across three providers, four themes and three sizes; Codex plugin search/no-results/error/retry/select are synthetic, Claude catalog browse/disabled reference and Gemini/Plan unavailable feedback; protocol responses synthetic');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
