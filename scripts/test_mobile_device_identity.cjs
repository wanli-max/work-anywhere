// Controlled catalog faults/races; interaction uses visible thread/machine controls.
const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const tid='11111111-1111-4111-a111-111111111111';
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try{
  for(const width of [1280,390])for(const desktop of [true,false]){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(6000);
   const errors=[],requests=[];let unknown=true,partial=false,longNames=false,holdA=false,releaseA;
   page.on('pageerror',error=>errors.push(error.message));
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.fakeStreams=[];window.EventSource=class extends EventTarget{
    constructor(url){super();this.url=url;this.readyState=1;window.fakeStreams.push(this);setTimeout(()=>this.onopen?.(),0)}close(){this.readyState=2}
   }});
   await page.route('**/*',async route=>{
    const request=route.request(),url=new URL(request.url()),path=url.pathname,machine=url.searchParams.get('machine')||'a';
    requests.push(path+'?'+machine);
    if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html')});
    if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js')});
    if(path==='/api/codex/projects'){
     if(holdA&&machine==='a'){holdA=false;await new Promise(resolve=>releaseA=resolve)}
     const machines=['a','b'].map(id=>({id,...(!unknown&&!partial?{label:'Desk '+id.toUpperCase()}:{})}));
     return route.fulfill({json:{provider:'multi',desktop_ui:desktop,machine,machines,...(!unknown?{device:'Endpoint '+machine}:{}),
      providers:[{id:'codex',ready:true}],projects:[{id:'project',name:'Project '+machine.toUpperCase()+(longNames?' — long project folder'.repeat(6):''),provider:'codex',
       threads:[{id:tid,title:'Same UUID '+machine.toUpperCase(),provider:'codex',model:'default',status:{type:'idle'},updated_at:100}]}]}});
    }
    if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',provider:'codex',name:'Synthetic'}]}});
    if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'answer',role:'assistant',text:'From '+machine}],next_cursor:null}});
    return route.fulfill({json:{}});
   });
   const open=async letter=>{if(await page.locator('#back').isVisible())await page.click('#back');await page.fill('#sessionSearch','Same UUID '+letter);try{await page.locator('.thread:visible').filter({hasText:'Same UUID '+letter}).first().click()}catch(error){console.error({width,desktop,errors,requests:requests.slice(-25),state:await page.evaluate(()=>({machine:currentMachine,machines,selected:selectedThread,projects:projects.map(p=>({name:p.name,machine:p._machine,source:p._sourceMachine})),busy:projectBusy}))});throw error}};
   const refresh=async()=>{if(await page.locator('#back').isVisible())await page.click('#back');if(desktop)await page.click('#refresh');else await page.reload()};
   await page.goto('http://workanywhere.test/');await open('A');
   await page.waitForFunction(()=>document.getElementById('threadProject').textContent.includes('读取'));
   assert(!(await page.locator('#threadProject').innerText()).includes('Desk B'),'unknown source never guesses another device');
   unknown=false;
   await refresh();
   await open('A');await page.waitForFunction(()=>document.getElementById('threadProject').textContent.includes('Desk A'));
   await page.evaluate(()=>window.oldStreams=[...window.fakeStreams]);
   if(desktop){
    if(await page.locator('#back').isVisible())await page.click('#back');
    holdA=true;await page.click('#refresh');
    for(let n=0;!releaseA&&n<100;n++)await page.waitForTimeout(20);
    assert(releaseA,'an A request is actually pending');
    await open('B');
   }else{
    if(await page.locator('#back').isVisible())await page.click('#back');
    await page.locator('#machineSwitch [data-machine="b"]').click();await open('B');
   }
   await page.waitForFunction(()=>document.getElementById('threadProject').textContent.includes('Desk B'));
   if(releaseA){const oldResponse=page.waitForResponse(r=>r.url().includes('/api/codex/projects')&&(new URL(r.url()).searchParams.get('machine')||'a')==='a');releaseA();await oldResponse;await page.waitForTimeout(200)}
   await page.evaluate(()=>{for(const stream of window.oldStreams){stream.dispatchEvent(new MessageEvent('changes',{data:JSON.stringify({offline:true})}));stream.onopen?.()}});
   assert((await page.locator('#threadProject').innerText()).includes('Desk B'),'late A response/stream cannot change B identity');
   partial=true;
   await refresh();await open('B');
   await page.waitForTimeout(200);const subtitle=await page.locator('#threadProject').innerText();
   assert(subtitle.includes('Project B')&&subtitle.includes('Desk B')&&!subtitle.includes('Desk A'),'partial labels preserve B identity: '+subtitle);
   longNames=true;await refresh();await open('B');
   await page.waitForFunction(()=>document.getElementById('threadProject').textContent.includes('long project'));
   const geometry=await page.evaluate(()=>{
    const node=document.getElementById('threadProject'),index=node.textContent.indexOf('Desk B'),range=document.createRange();
    range.setStart(node.firstChild,index);range.setEnd(node.firstChild,index+6);
    const r=range.getBoundingClientRect(),head=document.querySelector('.chat-head').getBoundingClientRect();
    return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,headBottom:head.bottom,width:innerWidth};
   });
   assert(geometry.left>=0&&geometry.right<=geometry.width&&geometry.bottom<=geometry.headBottom,'device remains visibly readable with long project: '+JSON.stringify(geometry));
   if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/device-long-'+(desktop?'desktop':'cli')+'-'+width+'.png',fullPage:true,animations:'disabled'})}
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS desktop/CLI at 1280/390: unknown source, same UUID on two machines, missing labels and late old catalog/SSE');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
