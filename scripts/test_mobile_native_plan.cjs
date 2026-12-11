const assert=require('node:assert/strict'),fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try{
  for(const provider of ['codex'])for(const theme of ['gemini-dark','gemini-light'])for(const [width,height] of [[390,844],[1280,900]]){
   const context=await browser.newContext({viewport:{width,height}}),page=await context.newPage(),errors=[];let posts=0,mode='default',busy=false,failRead=false,writeFail=false,holdRead=null;
   page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(theme=>{localStorage.setItem('workanywhere-theme',theme);window.EventSource=class extends EventTarget{close(){}}},theme);
   await page.route('**/*',async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
    if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
    if(path.endsWith('/collaboration-mode')){
      if(req.method()==='GET'&&holdRead){const held=holdRead;holdRead=null;held.seen();await held.wait;return route.fulfill({json:{control_version:1,known:true,mode:'plan',revision:'b'.repeat(64),can_change:true}})}
      if(req.method()==='POST'){posts++;if(writeFail)return route.fulfill({status:409,json:{error:'Synthetic writer conflict'}});const body=req.postDataJSON();assert.equal(body.expected_mode,mode);mode=body.mode}
      if(failRead)return route.fulfill({status:503,json:{error:'Synthetic offline'}});
      return route.fulfill({json:{control_version:1,known:true,mode,revision:'a'.repeat(64),can_change:!busy}})
    }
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
    await page.waitForFunction(()=>!document.getElementById('attachmentPlan').disabled);
    assert.match(await page.locator('#attachmentPlan').innerText(),/已关闭/);
    await page.click('#attachmentPlan');await page.waitForFunction(()=>document.getElementById('attachmentPlan').textContent.includes('已开启')&&!document.getElementById('attachmentPlan').disabled);
    assert.equal(mode,'plan');assert.equal(posts,1);
    assert.match(await page.locator('#reply').inputValue(),/Draft remains/);
    await page.click('#attachmentPlan');await page.waitForFunction(()=>document.getElementById('attachmentPlan').textContent.includes('已关闭')&&!document.getElementById('attachmentPlan').disabled);
    assert.equal(mode,'default');assert.equal(posts,2);
    writeFail=true;await page.click('#attachmentPlan');await page.waitForFunction(()=>document.getElementById('attachmentPlanHint').textContent.includes('Synthetic writer conflict'));
    assert(await page.locator('#attachmentPlan').isDisabled());assert.equal(posts,3);assert.equal(mode,'default');
    await page.keyboard.press('Escape');busy=true;await page.click('#attachmentAdd');await page.waitForFunction(()=>document.getElementById('attachmentPlanHint').textContent.includes('当前有任务'));
    assert(await page.locator('#attachmentPlan').isDisabled());assert.equal(posts,3);
    await page.keyboard.press('Escape');busy=false;failRead=true;await page.click('#attachmentAdd');await page.waitForFunction(()=>document.getElementById('attachmentPlanHint').textContent.includes('读取失败'));
    assert(await page.locator('#attachmentPlan').isDisabled());assert.equal(posts,3);
    await page.keyboard.press('Escape');failRead=false;writeFail=false;
    let release,seen;const entered=new Promise(resolve=>seen=resolve);holdRead={seen,wait:new Promise(resolve=>release=resolve)};
    await page.click('#attachmentAdd');await entered;await page.keyboard.press('Escape');await page.click('#attachmentAdd');
    await page.waitForFunction(()=>document.getElementById('attachmentPlan').textContent.includes('已关闭')&&!document.getElementById('attachmentPlan').disabled);
    release();await page.waitForLoadState('networkidle');
    assert.match(await page.locator('#attachmentPlan').innerText(),/已关闭/);assert.equal(posts,3);
    await page.keyboard.press('Escape');
    const enteredSwitch=new Promise(resolve=>seen=resolve);holdRead={seen,wait:new Promise(resolve=>release=resolve)};
    await page.click('#attachmentAdd');await enteredSwitch;
    await page.evaluate(async()=>{const p=projects[0],t={...p.threads[0],id:'22222222-2222-4222-a222-222222222222',title:'Other Plan thread'};p.threads.push(t);await openThread(p,t)});
    assert(await page.locator('#attachmentMenu').isHidden());
    await page.click('#attachmentAdd');await page.waitForFunction(()=>document.getElementById('attachmentPlan').textContent.includes('已关闭')&&!document.getElementById('attachmentPlan').disabled);
    release();await page.waitForLoadState('networkidle');assert.match(await page.locator('#attachmentPlan').innerText(),/已关闭/);assert.equal(posts,3);
    await page.keyboard.press('Escape');
    const enteredMachine=new Promise(resolve=>seen=resolve);holdRead={seen,wait:new Promise(resolve=>release=resolve)};
    await page.click('#attachmentAdd');await enteredMachine;
    const sameId=await page.evaluate(async()=>{const old=selectedThread.id,p={...selectedProject,_machine:'other-plan-machine'},t={...selectedThread,_machine:'other-plan-machine'};machines.push({id:'other-plan-machine',label:'Other synthetic machine'});await openThread(p,t);return old===selectedThread.id&&currentMachine==='other-plan-machine'});
    assert(sameId,'same UUID must be reopened on the other machine');
    await page.click('#attachmentAdd');await page.waitForFunction(()=>document.getElementById('attachmentPlan').textContent.includes('已关闭')&&!document.getElementById('attachmentPlan').disabled);
    release();await page.waitForLoadState('networkidle');assert.match(await page.locator('#attachmentPlan').innerText(),/已关闭/);assert.equal(posts,3);
    await page.keyboard.press('Escape');
    const enteredUser=new Promise(resolve=>seen=resolve);holdRead={seen,wait:new Promise(resolve=>release=resolve)};
    await page.click('#attachmentAdd');await enteredUser;await page.evaluate(()=>{accountPreferencesUser='synthetic-other-user'});
    release();await page.waitForLoadState('networkidle');assert(await page.locator('#attachmentPlan').isDisabled());assert.equal(posts,3);
    assert.deepEqual(errors,[]);console.log('PASS Plan menu',theme,width);
   }finally{await context.close()}
  }
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
