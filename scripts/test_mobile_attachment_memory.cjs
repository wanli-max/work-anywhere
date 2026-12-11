const assert=require('node:assert/strict'),fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try{
  for(const provider of ['codex'])for(const theme of ['gemini-dark'])for(const [width,height] of [[390,844],[1280,900]]){
   const context=await browser.newContext({viewport:{width,height}}),page=await context.newPage(),errors=[];let account=null,posts=0,mode='default',busy=false,failRead=false,writeFail=false,holdRead=null;
   page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(theme=>{localStorage.setItem('workanywhere-theme',theme);window.EventSource=class extends EventTarget{close(){}}},theme);
   await page.route('**/*',async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
    if(path==='/api/preferences')return route.fulfill({json:account?{user:account,revision:1,settings:{theme:'gemini-dark',sendMode:'confirm',runningSend:'queued',fastDelivery:'queue'}}:{}});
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
    const cdp=await context.newCDPSession(page),samples=[];
    async function sample(phase){await cdp.send('HeapProfiler.collectGarbage');const heap=await cdp.send('Runtime.getHeapUsage');const retained=await page.evaluate(()=>{const all=[...imageDrafts.values(),...fileDrafts.values()].flat();return {encodedCharacters:all.reduce((n,item)=>n+(item.data?.length||0),0),sourceBytes:all.reduce((n,item)=>n+(item.file?.size||0),0),activeReaders:all.filter(item=>item.reader).length}});samples.push({phase,...heap,...retained});return retained}
    await sample('baseline');
    await page.evaluate(()=>addComposerFiles([new File([new Uint8Array(4*1024*1024).fill(90)],'synthetic.bin',{type:'application/octet-stream'})]));
    await page.waitForFunction(()=>composerFiles()[0]?.data);
    const initial=await page.evaluate(()=>({id:composerFiles()[0].id,data:composerFiles()[0].data,key:imageDraftKey()}));
    account='alice';await page.evaluate(()=>syncAccountPreferences());
    assert.equal(await page.evaluate(()=>imageDraftKey()),initial.key,'first identity confirmation preserves pending draft ownership without rekeying readers');
    assert.equal(await page.evaluate(()=>composerFiles()[0].data),initial.data);
    await sample('active-initial');
    for(let round=0;round<3;round++){
      await page.evaluate(async()=>{const p=projects[0],t=p.threads.find(t=>t.id!==selectedThread.id)||{...selectedThread,id:'22222222-2222-4222-a222-222222222222',title:'Other memory thread'};if(!p.threads.includes(t))p.threads.push(t);await openThread(p,t)});
      const inactive=await page.evaluate(key=>{const item=fileDrafts.get(key)[0];return {data:item.data,reader:!!item.reader,fileSize:item.file.size,id:item.id}},initial.key);
      const retained=await sample('inactive-'+round);assert.equal(retained.encodedCharacters,0);
      assert.equal(inactive.data,null,'inactive base64 must be released');assert.equal(inactive.reader,false);assert.equal(inactive.fileSize,4*1024*1024);assert.equal(inactive.id,initial.id);
      await page.evaluate(async tid=>{const p=projects[0];await openThread(p,p.threads.find(t=>t.id===tid))},tid);
      await page.waitForFunction(()=>composerFiles()[0]?.data);
      assert.equal(await page.evaluate(()=>composerFiles()[0].data),initial.data,'restored bytes must match exactly');
      await sample('restored-'+round);
    }
    account='bob';await page.evaluate(()=>syncAccountPreferences());
    assert.equal(await page.evaluate(()=>composerAttachments().length),0,'another account must not inherit unsent originals');
    assert.equal(await page.locator('#imageAttachments').locator('.file-attachment,.image-attachment').count(),0,'old account previews must leave the current composer');
    assert.equal(await page.evaluate(key=>fileDrafts.get(key)[0].file.size,initial.key),4*1024*1024,'original remains recoverable for its owner');
    account='alice';await page.evaluate(()=>syncAccountPreferences());await page.waitForFunction(()=>composerFiles()[0]?.data);
    assert.equal(await page.evaluate(()=>composerFiles()[0].id),initial.id);assert.equal(await page.evaluate(()=>composerFiles()[0].data),initial.data,'owner return recovers identical unsent bytes');
    if(process.env.MEMORY_REPORT_DIR){fs.mkdirSync(process.env.MEMORY_REPORT_DIR,{recursive:true});fs.writeFileSync(process.env.MEMORY_REPORT_DIR+'/browser-draft-'+width+'.json',JSON.stringify({scope:'Chrome Runtime heap/backing storage after explicit test-only GC; not process RSS',samples},null,2))}
    assert.equal(posts,0);assert.deepEqual(errors,[]);console.log('PASS inactive attachment buffers',width);
   }finally{await context.close()}
  }
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
