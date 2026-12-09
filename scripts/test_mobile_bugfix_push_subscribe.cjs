const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace, 手机通知): when the cloud refuses the subscription after the browser subscribed, the
// browser drops its subscription too and the page says why, instead of showing 关闭通知 with nothing on the cloud.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],posts=[];
 const thread=(id,title)=>({id,title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300});
 const cli={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true}],projects:[{id:'p',name:'work-anywhere',provider:'claude',root:'/w',threads:[thread('11111111-1111-1111-1111-111111111111','第一条')]}]};
 const key='BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U';
 let subscribeReply={status:503,json:{error:'通知服务暂时不可用'}};
 const fakePush=`(()=>{
  let subscription=null;
  const pushManager={getSubscription:async()=>subscription,subscribe:async()=>{
   subscription={endpoint:'https://fcm.googleapis.com/fcm/send/abc',toJSON(){return {endpoint:this.endpoint,keys:{p256dh:'BPk',auth:'xyz'}}},unsubscribe:async()=>{subscription=null;window.__unsubscribed=(window.__unsubscribed||0)+1;return true}};return subscription}};
  const registration={pushManager};let registered=false;
  window.PushManager=function(){};
  window.Notification={permission:'default',requestPermission:async()=>{window.Notification.permission='granted';return 'granted'}};
  Object.defineProperty(navigator,'serviceWorker',{configurable:true,value:{register:async()=>{registered=true;return registration},
   ready:Promise.resolve(registration),getRegistration:async()=>registered?registration:undefined,addEventListener:()=>{}}});
  window.__browserSubscribed=async()=>Boolean(await pushManager.getSubscription());
 })()`;
 const page=await browser.newPage({viewport:{width:390,height:844}});page.setDefaultTimeout(5000);page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.addInitScript(fakePush);
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:cli});
  if(path==='/api/push/key')return route.fulfill({json:{publicKey:key}});
  if(request.method()==='POST'){posts.push(path);if(path==='/api/push/subscribe'&&subscribeReply)return route.fulfill(subscribeReply);return route.fulfill({json:{ok:true}})}
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const state=()=>page.evaluate(async()=>({status:document.querySelector('#pushStatus').textContent,button:document.querySelector('#pushToggle').textContent,browser:await window.__browserSubscribed()}));
 await page.click('#settingsButton');await page.waitForFunction(()=>document.querySelector('#pushStatus').textContent!=='');
 assert.deepEqual(await state(),{status:'未开启',button:'开启通知',browser:false});

 // The cloud refuses: the browser unsubscribes again, the button still offers 开启通知 and the reason is shown.
 await page.click('#pushToggle');
 await page.waitForFunction(()=>document.querySelector('#pushStatus').textContent.startsWith('开启失败'));
 assert.deepEqual(await state(),{status:'开启失败：通知服务暂时不可用',button:'开启通知',browser:false});
 assert.equal(await page.evaluate(()=>window.__unsubscribed),1);
 assert.deepEqual(posts,['/api/push/subscribe']);

 // A later try that the cloud accepts turns it on.
 subscribeReply=null;
 await page.click('#pushToggle');
 await page.waitForFunction(()=>document.querySelector('#pushToggle').textContent==='关闭通知');
 assert.deepEqual(await state(),{status:'已开启：等你批准、任务结束时通知这台设备',button:'关闭通知',browser:true});

 assert.deepEqual(errors,[]);
 console.log('PASS: a subscription the cloud refuses is dropped in the browser too, with the reason shown; a later try works');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
