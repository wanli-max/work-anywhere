const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// On the CLI workspace (bridge reports provider 'multi') the composer sends straight away:
// no confirmation dialog, queued on an idle session (into a running turn: test_mobile_steer.cjs), and errors
// show above the box instead of alert().
(async()=>{
 const browser=process.env.PREVIEW_CDP_URL?await chromium.connectOverCDP(process.env.PREVIEW_CDP_URL):await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const page=await browser.newPage({viewport:{width:process.env.IMAGE_MOBILE?390:1280,height:900}});page.setDefaultTimeout(5000);
 const errors=[],dialogs=[],posts=[];let failNext=null,hold=null;
 page.on('pageerror',e=>errors.push(e.message));
 page.on('dialog',d=>{dialogs.push(d.message());void d.dismiss()});
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude');localStorage.setItem('workanywhere-running-send','steer')});
 const idle='11111111-1111-1111-1111-111111111111',busy='22222222-2222-2222-2222-222222222222',local='12121212-1212-1212-1212-121212121212';
 const listing={desktop_ui:!!process.env.IMAGE_DESKTOP,image_paste:true,provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}],projects:[
  {id:'claude-mat',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[
   {id:idle,title:'Idle chat',provider:'claude',model:'sonnet',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300},
   {id:busy,title:'Busy chat',provider:'claude',model:'sonnet',status:{type:'active'},runtime_phase:'running',queued_count:0,updated_at:400},
   {id:local,title:'Terminal chat',provider:'claude',model:'sonnet',status:{type:'active'},runtime_phase:'running',queued_count:0,updated_at:350,external_active:true}]}]};
 if(process.env.IMAGE_MACHINES)Object.assign(listing,{machines:[{id:'217',label:'217'},{id:'218',label:'218'}],machine:'217'});
 if(process.env.ATTACHMENT_FEATURES)listing.file_attachments=true;
 const models={models:[{id:'default',name:'Claude 默认',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'},{id:'gpt-test',name:'GPT test',provider:'codex'}]};
 await page.route('**/*',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path==='/api/codex/models')return route.fulfill({json:models});
  if(request.method()==='POST'){
   posts.push({path,machine:new URL(request.url()).searchParams.get('machine'),body:JSON.parse(request.postData())});
   if(hold){const wait=hold;hold=null;await wait}
   if(failNext){const error=failNext;failNext=null;return route.fulfill({status:409,json:{error}})}
   return route.fulfill({status:202,json:{job_id:String(posts.length).repeat(32),thread_id:path.endsWith('/turns')?path.split('/')[4]:'new-thread',status:'waiting'}});
  }
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',text:'上一轮的回复'}],next_cursor:null}});
  if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'waiting'}});
  return route.fulfill({json:{}});
 });
 const open=id=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
 const confirmOpen=()=>page.evaluate(()=>document.querySelector('#confirmDialog').open);
 // The next POST is answered only when the returned function is called, as on a slow connection.
 const holdNextPost=()=>{let release;hold=new Promise(resolve=>release=resolve);return release};
 const posted=async count=>{for(let i=0;posts.length<count;i++){assert(i<250,'the POST never arrived');await page.waitForTimeout(20)}};
 const shownTexts=()=>page.locator('#messages .bubble, #live .bubble').allTextContents();

 if(process.env.ATTACHMENT_FEATURES)await page.addInitScript(()=>{
  window.captureMode='ok';window.stoppedTracks=0;
  Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{getDisplayMedia:async options=>{
   window.captureOptions=options;if(window.captureMode==='reject')throw new DOMException('cancelled','NotAllowedError');
   if(window.captureMode==='hold')await new Promise(resolve=>window.releaseCapture=resolve);
   const canvas=document.createElement('canvas');canvas.width=window.captureMode==='oversize'?3600:window.captureMode==='large'?720:160;canvas.height=canvas.width===160?80:canvas.width;const ctx=canvas.getContext('2d');if(['large','oversize'].includes(window.captureMode)){const pixels=ctx.createImageData(canvas.width,canvas.height);for(let at=0;at<pixels.data.length;at+=65536)crypto.getRandomValues(pixels.data.subarray(at,Math.min(at+65536,pixels.data.length)));ctx.putImageData(pixels,0,0)}else ctx.fillRect(0,0,160,80);window.captureCanvas=canvas;
   const stream=canvas.captureStream(10);for(const track of stream.getTracks()){const stop=track.stop.bind(track);track.stop=()=>{window.stoppedTracks++;stop()}}return stream;
  }}});
 });
 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>projects.length>0);
 await open(idle);await page.waitForSelector('[data-message-id="a1"]');


 const png='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=';
 async function paste(count=1,plain='',size=0){await page.evaluate(({png,count,plain,size})=>{
  const data=new DataTransfer();if(plain)data.setData('text/plain',plain);
  for(let i=0;i<count;i++)data.items.add(new File([size?(()=>{const bytes=new Uint8Array(size);bytes.set(Uint8Array.from(atob(png),c=>c.charCodeAt(0)));return bytes})():Uint8Array.from(atob(png),c=>c.charCodeAt(0))],'image.png',{type:'image/png'}));
  document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
 },{png,count,plain,size});await page.waitForFunction(()=>composerImages().every(image=>image.data))}
 if(process.env.ATTACHMENT_FEATURES){
  const choose=async files=>{await page.click('#attachmentAdd');await page.click('#attachmentFile');await page.locator('#attachmentFileInput').setInputFiles(files,{timeout:30000})};
  let confirmationError='';
  const confirmIfNeeded=async()=>{if(await confirmOpen()){await page.click('#confirmSend');await page.waitForFunction(()=>!document.querySelector('#confirmSend').disabled);if(await confirmOpen()){confirmationError=await page.locator('#rewriteError').innerText();await page.click('#confirmBack')}}};
  const send=async()=>{await page.click('#send');await confirmIfNeeded()};
  const note={name:'中文 notes.txt',mimeType:'text/plain',buffer:Buffer.from('file answer 7429')};
  await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  await page.waitForFunction(()=>composerImages().length===1&&composerImages()[0].data);
  assert.equal(posts.length,0,'capture never auto-sends');assert.equal(await page.evaluate(()=>window.stoppedTracks),1);
  assert.deepEqual(await page.evaluate(()=>window.captureOptions),{video:true,audio:false});
  await page.evaluate(()=>window.captureMode='reject');await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  await page.waitForFunction(()=>!screenshotBusy);assert.equal(await page.evaluate(()=>composerImages().length),1);
  assert.match(await page.locator('#composeError').innerText(),/取消|权限/);
  await page.evaluate(()=>window.captureMode='hold');await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  assert.equal(await page.locator('#send').isDisabled(),true,'capture in progress blocks sending');
  await page.waitForFunction(()=>!!window.releaseCapture);await open(busy);await page.evaluate(()=>window.releaseCapture());
  await page.waitForFunction(()=>!screenshotBusy&&[...imageDrafts.values()].flat().every(image=>image.file&&!image.data));
  assert.equal(await page.locator('#imageAttachments img').count(),0,'late capture does not attach to a different session');
  await open(idle);await page.waitForFunction(()=>composerImages().length===2&&composerImages().every(image=>image.data));assert.equal(await page.locator('#imageAttachments img').count(),2);
  await choose([note,{name:'sample.pdf',mimeType:'application/pdf',buffer:Buffer.from('%PDF-1.4\nfixture\n%%EOF')}]);
  await page.waitForFunction(()=>composerFiles().length===2&&composerFiles().every(file=>file.data));
  assert.equal(await page.locator('.file-attachment').count(),2);assert.match(await page.locator('.file-attachment').first().innerText(),/中文 notes.txt.*text\/plain.*B.*已就绪/s);
  await choose([]);assert.equal(await page.locator('.file-attachment').count(),2,'file picker cancellation keeps drafts');
  assert.equal(await page.locator('#attachmentFileInput').getAttribute('accept'),null);
  await choose([{name:'archive.zip',mimeType:'application/zip',buffer:Buffer.from([0,255,128])}]);await page.waitForFunction(()=>composerFiles().length===3&&composerFiles().every(file=>file.data));
  assert.equal(await page.evaluate(()=>composerFiles()[2].data.split(',')[1]),'AP+A');
  await page.locator('.file-attachment button[aria-label="移除文件"]').last().click();assert.equal(await page.locator('.file-attachment').count(),2);
  await choose([{name:'too-large.txt',mimeType:'text/plain',buffer:Buffer.alloc(20*1024*1024+1)}]);assert.equal(await page.locator('.file-attachment').count(),2);
  assert.match(await page.locator('#composeError').innerText(),/20 MiB/);
  await page.evaluate(()=>fileAttachmentsSupported=false);await send();await page.waitForSelector('#composeError:not(.hidden)');
  assert.equal(posts.length,0);assert.match(confirmationError||await page.locator('#composeError').innerText(),/不支持文件附件/);
  await page.evaluate(()=>fileAttachmentsSupported=true);failNext='暂时断线';await send();await posted(1);
  await page.waitForSelector('#composeError:not(.hidden)');assert.equal(await page.locator('.file-attachment').count(),2);
  assert.equal(posts[0].body.files.length,2);assert.equal(posts[0].body.images.length,2);assert.equal(posts[0].body.files[0].name,note.name);
  assert.equal(Buffer.from(posts[0].body.files[0].data.split(',')[1],'base64').toString(),'file answer 7429');
  if(process.env.TEST_SCREENSHOTS){fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/mixed-attachments-'+(process.env.IMAGE_MOBILE?'mobile':'desktop')+'.png',fullPage:true})}
  await page.locator('#imageAttachments .image-attachment button[aria-label="删除图片"]').evaluateAll(buttons=>buttons.forEach(button=>button.click()));
  await page.locator('.file-attachment button[aria-label="移除文件"]').last().click();
  await page.fill('#reply','');const plainEnterSends=await page.evaluate(()=>enterSends());await page.locator('#reply').press('Enter');if(!plainEnterSends){assert.equal(posts.length,1,'touch Enter remains newline');await page.locator('#reply').press('Control+Enter')}await confirmIfNeeded();await posted(2);await page.waitForFunction(()=>composerFiles().length===0);
  assert.equal(posts[1].body.text,'');assert.equal(posts[1].body.files.length,1);assert.equal(posts[1].body.images,undefined);
  await page.evaluate(()=>{const Native=window.FileReader;window.failFileRead=true;window.FileReader=class extends Native{readAsDataURL(file){if(window.failFileRead){window.failFileRead=false;this.dispatchEvent(new ProgressEvent('error'));return}super.readAsDataURL(file)}}});
  await choose([note]);await page.waitForSelector('.file-attachment .attachment-retry');assert.equal(await page.locator('#send').isDisabled(),true);
  await page.locator('.attachment-retry').click();await page.waitForFunction(()=>composerFiles().every(file=>file.data));
  assert.match(await page.locator('.file-attachment').innerText(),/已就绪/);
  await page.locator('.file-attachment button[aria-label="移除文件"]').click();
  await page.evaluate(()=>{const Native=window.FileReader;window.heldFileReads=[];window.FileReader=class extends Native{readAsDataURL(file){window.heldFileReads.push(()=>super.readAsDataURL(file))}}});
  await choose([note]);assert.equal(await page.locator('#send').isDisabled(),true);
  await page.locator('#reply').press('Enter');assert.equal(posts.length,2,'pending file cannot be sent');
  await open(busy);await page.evaluate(()=>window.heldFileReads.splice(0).forEach(read=>read()));
  assert(await page.evaluate(()=>[...fileDrafts.values()].flat().every(file=>!file.data&&!file.reader&&file.file)),'inactive file keeps source without encoded copy');
  await page.evaluate(()=>{window.FileReader=Object.getPrototypeOf(window.FileReader)});
  assert.equal(await page.locator('.file-attachment').count(),0,'late file stays with original session');
  await open(idle);await page.waitForFunction(()=>composerFiles()[0]?.data);assert.equal(await page.locator('.file-attachment').count(),1);
  if(process.env.IMAGE_MACHINES){
   await page.evaluate(()=>switchMachine('218'));await open(idle);assert.equal(await page.locator('.file-attachment').count(),0,'same-ID machine has independent files');
   await page.evaluate(()=>switchMachine('217'));await open(idle);assert.equal(await page.locator('.file-attachment').count(),1);
  }
  await page.evaluate(()=>window.captureMode='hold');await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  await page.waitForFunction(()=>!!window.releaseCapture&&composerImages().some(image=>image.capture));
  await page.locator('.image-attachment button[aria-label="删除图片"]').click();
  await page.evaluate(()=>window.releaseCapture());await page.waitForFunction(()=>!screenshotBusy);
  assert.equal(await page.locator('#imageAttachments img').count(),0,'removed pending capture must not reappear');
  await page.evaluate(()=>window.captureMode='large');await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  await page.waitForFunction(()=>!screenshotBusy);assert.equal(await page.locator('#imageAttachments img').count(),1,'normal screenshot above 1MiB accepted');
  assert((await page.evaluate(()=>composerImages()[0].size))>1024*1024);
  await page.locator('.image-attachment button[aria-label="删除图片"]').click();
  await page.evaluate(()=>window.captureMode='oversize');await page.click('#attachmentAdd');await page.click('#attachmentScreenshot');
  await page.waitForFunction(()=>!screenshotBusy);assert.equal(await page.locator('#imageAttachments img').count(),0,'over 20MiB screenshot rejected');
  assert.equal(await page.locator('.file-attachment').count(),1,'oversize screenshot preserves existing file');
  assert.match(await page.locator('#composeError').innerText(),/20 MiB/);
  await page.evaluate(()=>Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{}}));await page.click('#attachmentAdd');
  assert.equal(await page.locator('#attachmentScreenshot').isDisabled(),true);assert.match(await page.locator('#attachmentScreenshotHint').innerText(),/不支持/);
  assert.deepEqual(errors,[]);console.log('PASS: synthetic screen capture pipeline/stop/cancel/isolation; file cards, mixed/file-only payloads, limits, old bridge, retry and file picker cancellation');return;
 }
 // Hold the actual FileReader completion: no incomplete attachment may be posted,
 // and completing a read in another session must not put it in that session.
 await page.evaluate(()=>{
  const NativeReader=window.FileReader;window.heldImageReads=[];
  window.FileReader=class extends NativeReader{readAsDataURL(file){window.heldImageReads.push(()=>super.readAsDataURL(file))}};
  const data=new DataTransfer();data.items.add(new File([new Uint8Array([137,80,78,71])],'hold.png',{type:'image/png'}));
  document.querySelector('#reply').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
 });
 assert.equal(await page.locator('#send').isDisabled(),true,'read in progress disables send');
 await page.locator('#reply').press('Enter');assert.equal(posts.length,0);
 if(!process.env.IMAGE_DESKTOP){
  await page.evaluate(()=>{selectedThread.native_import_available=true;document.querySelector('#reply').value='继续看图';document.querySelector('#importFullContinuation').click()});
  await page.waitForTimeout(50);assert.equal(posts.length,0,'full-context continuation cannot post an incomplete image');
  assert.match(await page.locator('#composeError').innerText(),/读取/);
  await page.fill('#reply','');
 }
 await open(busy);assert.equal(await page.locator('#imageAttachments img').count(),0);
 await page.evaluate(()=>{window.heldImageReads.splice(0).forEach(read=>read())});
 assert(await page.evaluate(()=>[...imageDrafts.values()].flat().every(image=>!image.data&&!image.reader&&image.file)),'inactive image keeps source without encoded copy');
 await page.evaluate(()=>{window.FileReader=Object.getPrototypeOf(window.FileReader)});
 assert.equal(await page.locator('#imageAttachments img').count(),0,'late read stays in original session');
 await open(idle);await page.waitForFunction(()=>composerImages()[0]?.data);assert.equal(await page.locator('#imageAttachments img').count(),1);
 await page.locator('#imageAttachments button').click();
 // Restore the reader before exercising normal image payloads.
 // FileReader restored before re-entering the source session.
 // Photo selection and clipboard share one draft, budget and send lifecycle.
 await page.click('#attachmentAdd');assert.equal(await page.getAttribute('#attachmentAdd','aria-expanded'),'true');
 await page.locator('#attachmentAdd').press('Escape');assert.equal(await page.getAttribute('#attachmentAdd','aria-expanded'),'false');
 await page.click('#attachmentAdd');await page.click('#attachmentPhoto');
 await page.locator('#attachmentPhotoInput').setInputFiles([{name:'photo.png',mimeType:'image/png',buffer:process.env.TEST_SCREENSHOTS?fs.readFileSync('ignore_docs/acceptance/F001-vision-check.png'):Buffer.from(png,'base64')}]);
 await page.waitForFunction(()=>composerImages().length===1&&composerImages()[0].data);
 await paste();assert.equal(await page.locator('#imageAttachments img').count(),2,'photo and paste use the same draft');
 await page.click('#attachmentAdd');await page.click('#attachmentPhoto');
 await page.locator('#attachmentPhotoInput').setInputFiles([]);
 assert.equal(await page.locator('#imageAttachments img').count(),2,'cancel keeps the draft');assert.equal(posts.length,0);
 const bounds=await page.evaluate(()=>['attachmentAdd','send','reply'].map(id=>{const r=document.getElementById(id).getBoundingClientRect();return {id,left:r.left,right:r.right,width:r.width}}));
 assert(bounds.find(r=>r.id==='attachmentAdd').left<bounds.find(r=>r.id==='send').left,'plus stays at the left of the action row');
 for(const r of bounds)assert(r.left>=0&&r.right<= (process.env.IMAGE_MOBILE?390:1280)&&r.width>0,'composer control fits: '+r.id);
 if(process.env.TEST_SCREENSHOTS){
  fs.mkdirSync(process.env.TEST_SCREENSHOTS,{recursive:true});await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/photos-'+(process.env.IMAGE_MOBILE?'mobile':'desktop')+'.png',fullPage:true});await page.click('#attachmentAdd');
  await page.screenshot({path:process.env.TEST_SCREENSHOTS+'/attachments-'+(process.env.IMAGE_MOBILE?'mobile':'desktop')+'.png',fullPage:true});await page.locator('#attachmentAdd').press('Escape');
 }
 await page.locator('#imageAttachments button').evaluateAll(buttons=>buttons.forEach(button=>button.click()));
 if(process.env.IMAGE_MACHINES){
  await paste();
  const switchTo=async machine=>{await page.evaluate(machine=>switchMachine(machine),machine);await open(idle)};
  await switchTo('218');assert.equal(await page.locator('#imageAttachments img').count(),0,'same thread ID on another machine has no attachments');
  await paste(2);
  await switchTo('217');assert.equal(await page.locator('#imageAttachments img').count(),1,'original machine keeps its draft');
  failNext='机器暂时断线';await page.click('#send');await posted(1);await page.waitForSelector('#composeError:not(.hidden)');
  assert.equal(posts[0].machine,'217');assert.equal(posts[0].body.images.length,1);
  await switchTo('218');assert.equal(await page.locator('#imageAttachments img').count(),2,'failure leaves other machine draft untouched');
  await page.click('#send');await posted(2);await page.waitForFunction(()=>composerImages().length===0);
  assert.equal(posts[1].machine,'218');assert.equal(posts[1].body.images.length,2);
  await switchTo('217');assert.equal(await page.locator('#imageAttachments img').count(),1,'failed machine draft remains retryable');
  await page.click('#send');await posted(3);await page.waitForFunction(()=>composerImages().length===0);
  assert.equal(posts[2].machine,'217');assert.equal(posts[2].body.images[0].data,'data:image/png;base64,'+png);
  assert.deepEqual(errors,[]);console.log('PASS: same-ID cross-machine image draft isolation, routed payloads, failure and retry');return;
 }
 await paste(2,'看看这些图');
 assert.equal(await page.locator('#imageAttachments img').count(),2);
 assert.equal(await page.inputValue('#reply'),'看看这些图');
 await page.locator('#imageAttachments button').first().click();
 assert.equal(await page.locator('#imageAttachments img').count(),1);
 await open(busy);assert.equal(await page.locator('#imageAttachments img').count(),0,'draft stays with its session');
 await open(idle);await page.waitForFunction(()=>composerImages()[0]?.data);assert.equal(await page.locator('#imageAttachments img').count(),1);
 if(process.env.IMAGE_DESKTOP){
  await page.fill('#reply','');await page.locator('#reply').press('Enter');
  if(await page.locator('#confirmDialog').evaluate(dialog=>dialog.open))await page.click('#confirmSend');
  await posted(1);await page.waitForFunction(()=>composerImages().length===0);
  assert.equal(posts[0].body.images[0].data,'data:image/png;base64,'+png);
  assert.deepEqual(errors,[]);console.log('PASS: desktop UI image paste, preview, session isolation and image-only Enter confirmation');return
 }
 failNext='暂时断线';await page.click('#send');await posted(1);
 await page.waitForSelector('#composeError:not(.hidden)');
 assert.equal(await page.locator('#imageAttachments img').count(),1,'failed sends retain images');
 assert.equal(posts[0].body.images[0].data,'data:image/png;base64,'+png);
 await page.fill('#reply','');await page.locator('#reply').press('Enter');await posted(2);
 await page.waitForFunction(()=>composerImages().length===0);
 assert.equal(posts[1].body.text,'','image-only Enter sends with the original empty body');
 if(process.env.IMAGE_DESKTOP){assert.deepEqual(errors,[]);console.log('PASS: desktop UI image paste, preview, retry and image-only Enter');return}
 await open(busy);await paste();
 assert.notEqual(await page.locator('#send').innerText(),'■ 停止','image-only draft never stops a task');
 await page.click('#send');await posted(3);await page.waitForFunction(()=>composerImages().length===0);
 assert.equal(posts[2].body.mode,'insert','Claude direct delivery uses the explicit insert protocol');assert.equal(posts[2].body.images.length,1);
 await paste(4);await paste();assert.equal(await page.locator('#imageAttachments img').count(),4);
 assert.match(await page.locator('#composeError').innerText(),/最多/);
 await page.locator('#imageAttachments button').evaluateAll(buttons=>buttons.forEach(button=>button.click()));
 await paste(1,'',2*1024*1024);assert.equal(await page.locator('#imageAttachments img').count(),1,'above 1MiB paste accepted');
 assert.equal(await page.evaluate(()=>composerImages()[0].size),2*1024*1024);
 await page.evaluate(()=>addComposerFiles([new File([new Uint8Array(18*1024*1024)],'exact-budget.bin',{type:'application/octet-stream'})]));
 await page.waitForFunction(()=>composerFiles()[0]?.data);
 assert.equal(await page.locator('.file-attachment').count(),1,'20MiB combined draft accepted');
 await page.evaluate(()=>addComposerFiles([new File(['x'],'over.bin',{type:'application/octet-stream'})]));
 assert.equal(await page.locator('.file-attachment').count(),1,'one byte over budget preserves prior draft');
 assert.match(await page.locator('#composeError').innerText(),/20 MiB/);
 await page.locator('.file-attachment button[aria-label="移除文件"]').click();
 await page.locator('.image-attachment button[aria-label="删除图片"]').click();
 await paste(1,'',20*1024*1024+1);assert.equal(await page.locator('#imageAttachments img').count(),0);
 assert.match(await page.locator('#composeError').innerText(),/20 MiB/);
 listing.image_paste=false;await paste();await page.evaluate(()=>{imagePasteSupported=false});const beforeOld=posts.length;await page.click('#send');await page.waitForSelector('#composeError:not(.hidden)');assert.equal(posts.length,beforeOld);assert.match(await page.locator('#composeError').innerText(),/更新桥接/);
 assert.deepEqual(errors,[]);console.log('PASS: paste previews, delete, mixed text, session isolation, retry, image-only Enter, busy send, count/size limits');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
