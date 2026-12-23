'use strict';
// BEGIN shared language runtime
// Bind static labels before any user data is rendered. Dynamic views call
// uiText only on UI strings, never on a rendered message or a project name.
function initLanguage(labels) {
  const key = 'wa-ui-language';
  let language;
  try { language = localStorage.getItem(key) } catch {}
  const index = ['en', 'ja'].indexOf(language);
  if (index < 0) language = 'zh-CN';
  document.documentElement.lang = language;
  function translate(text) {
    if (index < 0 || typeof text !== 'string') return text;
    const source = text.trim();
    const pair = Object.hasOwn(labels, source) && labels[source];
    if (!pair) return text;
    const label = pair[index];
    const offset = text.indexOf(source);
    const before = text.slice(0, offset), after = text.slice(offset + source.length);
    return (before && label.startsWith(' ') ? before.trimEnd() : before) + label +
      (after && label.endsWith(' ') ? after.trimStart() : after);
  }
  function apply(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (node.nodeType === Node.TEXT_NODE) {
        if (node.parentElement?.matches('style,script,code,pre,textarea,[translate=no]')) continue;
        const text = translate(node.data);
        if (node.data !== text) node.data = text;
      } else {
        for (const attr of ['aria-label','aria-description','placeholder','title','label','alt']) {
          if (node.hasAttribute(attr)) node.setAttribute(attr, translate(node.getAttribute(attr)));
        }
        if (node.tagName === 'TEMPLATE') apply(node.content);
      }
    }
  }
  if (index >= 0) apply(document);
  const select = document.getElementById('uiLanguage');
  if (select) {
    select.value = language;
    select.onchange = () => {
      const next = select.value;
      if (next === language) return;
      if (translate.beforeChange && !translate.beforeChange()) {
        select.value = language;
        return;
      }
      try { localStorage.setItem(key, next) }
      catch {
        select.value = language;
        alert(translate('无法保存语言设置，请允许浏览器使用本地存储。'));
        return;
      }
      location.reload();
    };
  }
  translate.format = (source, values) => translate(source).replace(/[{](\w+)[}]/g,
    (token, name) => Object.hasOwn(values, name) ? String(values[name]) : token);
  translate.applyLabels = apply;
  return translate;
}
// END shared language runtime
const uiText = initLanguage({
  "和好友电话讨论 · Work Anywhere": ["Call a friend · Work Anywhere","通話 · Work Anywhere"],
  "和好友电话讨论": ["Call a friend","友人と通話"],
  "返回工作台": ["Back to workspace","ワークスペースに戻る"],
  "正在检查会议服务…": ["Checking meeting service…","会議サービスを確認中…"],
  "发起两人会议": ["Start a 1:1 meeting","2 人で会議"],
  "选择会议方案要交给哪个项目。邀请同事用自己的 Work Anywhere 账号加入。": ["Choose a project for the meeting plan. Invite a colleague to join with their own account.","プランの送信先を選択し、相手を自分のアカウントで参加するよう招待します。"],
  "执行电脑": ["Computer","実行する PC"],
  "执行项目": ["Project","対象プロジェクト"],
  "创建会议": ["Create meeting","会議を作成"],
  "会议通话": ["Call","通話"],
  "复制邀请链接": ["Copy invitation link","招待リンクをコピー"],
  "分享邀请": ["Share invitation","招待を共有"],
  "双方同意后加入：麦克风声音用于通话；启用转写时，声音会发送给豆包，文字保存在会议中并用于 API 总结。原始音频不落盘。建议戴耳机。": ["Both participants must agree. Microphone audio is used for the call. When transcription is enabled, Doubao receives audio and the meeting stores text for API summaries. Raw audio is never saved to disk. Headphones recommended.","双方の同意が必要です。マイク音声は通話に使います。文字起こし時は音声を Doubao に送り、テキストを会議に保存して API 要約に使います。生音声はディスクに保存しません。イヤホンを推奨します。"],
  "我同意通话与会议转写": ["I agree to the call and transcription","通話と文字起こしに同意します"],
  "加入语音": ["Join audio","音声で参加"],
  "关闭麦克风": ["Mute","ミュート"],
  "离开通话": ["Leave call","通話を退出"],
  "尚未加入": ["Not joined","未参加"],
  "手机锁屏或切到后台可能暂停通话；会议期间请保持此页面打开。": ["Keep this page open. Locking your phone or switching apps may pause the call.","画面ロックやアプリ切り替えで通話が止まる場合があります。このページを開いたままにしてください。"],
  "会议记录": ["Transcript","会議記録"],
  "加入后，转写内容会显示在这里。": ["Transcripts appear here after joining.","参加後ここに文字起こしが表示されます。"],
  "任务方案": ["Task plan","タスクプラン"],
  "生成／更新方案": ["Generate or update","生成・更新"],
  "根据已经完成转写的发言生成。请等最后一句记录出现后再生成。": ["Wait for the last sentence. Only transcribed speech is included.","文字起こし済みの発言のみ使用します。最後の発言をお待ちください。"],
  "尚未生成方案": ["No plan yet","プラン未生成"],
  "开启口头确认": ["Enable voice confirmation","音声確認を有効化"],
  "确认执行此方案": ["Confirm and run","確認して実行"],
  "结束会议": ["End meeting","会議を終了"],
  "语音、转写和总结服务已配置。": ["Audio, transcription and summaries are configured.","音声、文字起こし、要約を設定済みです。"],
  "通话中继未配置，跨网络连接可能失败": ["No relay. Cross-network calls may fail.","中継未設定。ネットワーク間の接続は失敗する場合があります"],
  "总结 API 未配置": ["Summary API unavailable","要約 API 未設定"],
  "豆包转写未配置": ["Doubao transcription unavailable","Doubao 未設定"],
  "会议已结束。": ["Meeting ended.","会議終了。"],
  "发送结果尚不确定。请先到工作台查看是否已创建任务，系统不会自动重复发送。": ["Delivery unclear. Check the workspace. No automatic retry.","未確認です。ワークスペースを確認してください。自動再送はしません。"],
  "正在发送；请勿重复操作。": ["Sending. Do not repeat.","送信中。再送しないでください。"],
  "已发送到选定项目，可返回工作台查看任务。": ["Sent to project. Check tasks in the workspace.","送信しました。ワークスペースで確認できます。"],
  "请主持人在 60 秒内说：“": ["Host, say this within 60 seconds “","主催者は 60 秒以内に次の文を読み上げてください “"],
  "方案版本": ["Plan version","プランの版"],
  "豆包转写尚未配置。": ["Doubao transcription not configured.","Doubao 未設定です。"],
  "等待发言转写…": ["Waiting for transcript…","文字起こし待ち…"],
  "· 未连接": ["· Offline","· 未接続"],
  "· 已加入": ["· Joined","· 参加済み"],
  "· 主持人": ["· Host","· 主催者"],
  "请先加入会议并确保转写正常": ["Join first and check transcription","参加して文字起こしを確認してください"],
  "方案已生成，确认后才会执行。": ["Plan ready. Confirm to run.","プランを生成しました。確認後に実行します。"],
  "正在根据已转写的会议记录生成方案…": ["Generating plan from transcript…","記録からプランを生成中…"],
  "已离开通话": ["Left call","退出しました"],
  "打开麦克风": ["Unmute","ミュート解除"],
  "已加入语音；豆包未配置，本次不会产生转写。": ["Joined without transcription. Doubao is not configured.","参加しました。Doubao 未設定のため文字起こしは無効です。"],
  "已加入，会议转写已启用。": ["Joined with transcription enabled.","参加しました。文字起こしは有効です。"],
  "当前浏览器不支持麦克风，请用 Safari 或 Chrome 打开 HTTPS 页面": ["Microphone unavailable. Open over HTTPS in Safari or Chrome.","Safari か Chrome で HTTPS 接続してください"],
  "请先勾选同意通话与转写": ["Agree to the call and transcription first","通話と文字起こしへの同意が必要です"],
  "上传网络跟不上，转写已暂停，请重新加入会议。": ["Slow upload. Transcription paused. Rejoin.","通信遅延で文字起こしが停止しました。再参加してください。"],
  "。通话可以继续，但新发言不会进入方案。": [". The call continues. New speech will be excluded.","。通話は続行できますが新しい発言は対象外です。"],
  "转写暂停：": ["Transcription paused · ","文字起こし停止 · "],
  "等待同事加入": ["Waiting for participant","参加待ち"],
  "通话已关闭": ["Call closed","通話終了"],
  "连接失败，请离开后重新加入；跨网络通话需要 TURN 中继。": ["Rejoin the call. Cross-network calls require TURN.","再参加してください。ネットワーク間の通話には TURN が必要です。"],
  "语音连接暂时中断": ["Audio interrupted","音声中断"],
  "正在建立语音连接…": ["Connecting audio…","音声接続中…"],
  "语音已连接": ["Audio connected","音声接続済み"],
  "请点击音频播放按钮，开启同事的声音。": ["Press play to hear your colleague.","再生ボタンで音声を有効にしてください。"],
  "邀请链接已复制。": ["Invitation copied.","招待をコピーしました。"],
  "会议已创建，邀请同事加入后开始通话。": ["Meeting created. Invite your colleague to join.","会議を作成しました。相手を招待してください。"],
  "请求失败": ["Request failed","リクエスト失敗"],
  "登录已失效，请返回工作台登录后重新打开会议链接": ["Sign in to the workspace and reopen this link","再ログインしてリンクを開き直してください"]
});

const $=id=>document.getElementById(id);
try{document.documentElement.dataset.theme=localStorage.getItem('workanywhere-theme')||'gemini-light';}catch{}
const params=new URLSearchParams(location.hash.slice(1));
let roomId=params.get('room'),invitation=params.get('invite')||'',config={},state=null;
let stream=null,peer=null,audioContext=null,audioNode=null,cursor=0,polling=false,offered=false;
let audioQueue=[],uploading=false,audioSeq=0,asrFailed=false,executing=false,joined=false,icePending=[];
const status=text=>{$('status').textContent=text;};
async function api(path,body){
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),60000);
  try{
    const r=await fetch(path,{signal:controller.signal,headers:body===undefined?{}:{'Content-Type':'application/json'},method:body===undefined?'GET':'POST',body:body===undefined?undefined:JSON.stringify(body)});
    if(r.status===401||r.redirected)throw new Error(uiText('登录已失效，请返回工作台登录后重新打开会议链接'));
    const data=await r.json();if(!r.ok)throw new Error(data.error||uiText('请求失败'));return data;
  }finally{clearTimeout(timer);}
}
const action=(name,body={})=>api(`/api/meetings/${roomId}/${name}`,body);
function bind(id,fn){$(id).onclick=async()=>{const button=$(id);button.disabled=true;try{await fn();}catch(e){status(e.message);}finally{button.disabled=false;}};}
async function projects(){
  const wanted=$('machine').value;
  const data=await api('/api/codex/projects'+(wanted?'?machine='+encodeURIComponent(wanted):''));
  if(!$('machine').options.length){for(const m of data.machines||[])$('machine').add(new Option(m.label||m.id,m.id));$('machine').value=data.machine||'';}
  $('project').replaceChildren();for(const p of data.projects||[])$('project').add(new Option(p.name,p.id));
  $('create').disabled=!$('project').options.length;
}
function showRoom(){
  $('setup').hidden=true;$('room').hidden=false;$('notes').hidden=false;$('planSection').hidden=false;
  $('generate').hidden=true;$('end').hidden=true;
}
function inviteURL(){return location.origin+'/meetings#room='+encodeURIComponent(roomId)+'&invite='+encodeURIComponent(invitation);}
bind('create',async()=>{
  const data=await api('/api/meetings?machine='+encodeURIComponent($('machine').value),{project:$('project').value});
  roomId=data.id;invitation=data.invite;history.replaceState(null,'','#room='+roomId+'&invite='+invitation);showRoom();
  $('invite').hidden=false;$('share').hidden=!navigator.share;status(uiText('会议已创建，邀请同事加入后开始通话。'));await poll();
});
bind('invite',async()=>{try{await navigator.clipboard.writeText(inviteURL());status(uiText('邀请链接已复制。'));}catch{$('inviteLink').hidden=false;$('inviteLink').textContent=inviteURL();}});
bind('share',async()=>{await navigator.share({title:uiText('和好友电话讨论'),url:inviteURL()});});
$('machine').onchange=()=>projects().catch(e=>status(e.message));
let sessionEpoch=0,pollTimer=0;
function newPeer(keepPending=false){
  if(peer)peer.close();if(!keepPending)icePending=[];
  peer=new RTCPeerConnection({iceServers:config.ice_servers||[]});
  for(const track of stream.getTracks())peer.addTrack(track,stream);
  peer.onicecandidate=e=>{if(e.candidate)action('signal',{type:'candidate',candidate:e.candidate.toJSON()}).catch(e=>status(e.message));};
  peer.ontrack=e=>{$('remote').srcObject=e.streams[0];$('remote').hidden=false;$('remote').play().catch(()=>status(uiText('请点击音频播放按钮，开启同事的声音。')));};
  peer.onconnectionstatechange=()=>{$('connection').textContent=({connected:uiText('语音已连接'),connecting:uiText('正在建立语音连接…'),disconnected:uiText('语音连接暂时中断'),failed:uiText('连接失败，请离开后重新加入；跨网络通话需要 TURN 中继。'),closed:uiText('通话已关闭')})[peer.connectionState]||uiText('等待同事加入');};
}
async function offer(){
  if(!joined||offered)return;offered=true;
  try{newPeer();await peer.setLocalDescription(await peer.createOffer());await action('signal',{type:'offer',sdp:peer.localDescription});}
  catch(e){offered=false;throw e;}
}
async function signal(payload){
  if(!joined)return;
  if(payload.type==='ready'&&state?.self===state?.host){offered=false;await offer();return;}
  if(payload.type==='offer'){
    const queued=icePending.slice();
    newPeer(true);icePending=[];
    await peer.setRemoteDescription(payload.sdp);
    for(const candidate of queued){try{await peer.addIceCandidate(candidate)}catch{}}
    await peer.setLocalDescription(await peer.createAnswer());
    await action('signal',{type:'answer',sdp:peer.localDescription});
  }else if(payload.type==='answer'&&peer?.signalingState==='have-local-offer'){
    await peer.setRemoteDescription(payload.sdp);
    for(const candidate of icePending){try{await peer.addIceCandidate(candidate)}catch{}}icePending=[];
  }else if(payload.type==='candidate'){
    if(peer?.remoteDescription){try{await peer.addIceCandidate(payload.candidate)}catch{}}else icePending.push(payload.candidate);
  }
}
async function upload(epoch=sessionEpoch){
  if(uploading||asrFailed||epoch!==sessionEpoch)return;uploading=true;
  try{
    while(audioQueue.length&&epoch===sessionEpoch){
      const chunk=audioQueue[0];
      const bytes=new Uint8Array(chunk);let binary='';for(const b of bytes)binary+=String.fromCharCode(b);
      await action('audio',{seq:audioSeq,audio:btoa(binary)});
      if(epoch!==sessionEpoch)return;
      audioSeq++;audioQueue.shift();
    }
  }catch(e){
    if(epoch===sessionEpoch){asrFailed=true;audioQueue=[];status(uiText('转写暂停：')+e.message+uiText('。通话可以继续，但新发言不会进入方案。'));}
  }finally{uploading=false;if(audioQueue.length&&joined&&!asrFailed)void upload(sessionEpoch);}
}
async function beginAudio(){
  if(!config.asr)return;
  const epoch=sessionEpoch;
  audioContext=new AudioContext();await audioContext.audioWorklet.addModule('/assets/meeting-audio.js');await audioContext.resume();
  const source=audioContext.createMediaStreamSource(stream);audioNode=new AudioWorkletNode(audioContext,'meeting-audio');
  const silence=audioContext.createGain();silence.gain.value=0;source.connect(audioNode).connect(silence).connect(audioContext.destination);
  audioSeq=0;asrFailed=false;
  audioNode.port.onmessage=e=>{if(!joined||asrFailed||epoch!==sessionEpoch)return;if(audioQueue.length>=20){asrFailed=true;audioQueue=[];status(uiText('上传网络跟不上，转写已暂停，请重新加入会议。'));return;}audioQueue.push(e.data);void upload(epoch);};
}
bind('join',async()=>{
  if(!$('consent').checked)throw new Error(uiText('请先勾选同意通话与转写'));
  if(!navigator.mediaDevices?.getUserMedia)throw new Error(uiText('当前浏览器不支持麦克风，请用 Safari 或 Chrome 打开 HTTPS 页面'));
  stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false});
  try{
    sessionEpoch++;
    await action('join',{invite:invitation,consent:true});joined=true;offered=false;
    const snapshot=await api('/api/meetings/'+roomId);state=snapshot;cursor=snapshot.cursor;
    newPeer();await beginAudio();$('join').hidden=true;$('mute').hidden=false;$('mute').textContent=uiText('关闭麦克风');$('leave').hidden=false;
    $('consent').disabled=true;
    if(state.self!==state.host)await action('signal',{type:'ready'});
    status(config.asr?uiText('已加入，会议转写已启用。'):uiText('已加入语音；豆包未配置，本次不会产生转写。'));await poll();
  }catch(e){await leave();throw e;}
});
bind('mute',async()=>{const track=stream?.getAudioTracks()[0];if(track){track.enabled=!track.enabled;$('mute').textContent=track.enabled?uiText('关闭麦克风'):uiText('打开麦克风');}});
async function leave(){
  sessionEpoch++;
  joined=false;offered=false;peer?.close();peer=null;icePending=[];
  stream?.getTracks().forEach(t=>t.stop());stream=null;
  if($('remote')){$('remote').srcObject=null;$('remote').hidden=true;}
  try{audioNode?.disconnect();}catch{}audioNode=null;
  try{if(audioContext)await audioContext.close();}catch{}audioContext=null;audioQueue=[];
  try{await action('leave');}catch{}
  $('join').hidden=false;$('mute').hidden=true;$('mute').textContent=uiText('关闭麦克风');$('leave').hidden=true;$('consent').disabled=false;$('connection').textContent=uiText('已离开通话');
}
bind('leave',leave);
bind('generate',async()=>{status(uiText('正在根据已转写的会议记录生成方案…'));await action('plan');await poll();status(uiText('方案已生成，确认后才会执行。'));});
bind('arm',async()=>{if(!joined||asrFailed||!config.asr)throw new Error(uiText('请先加入会议并确保转写正常'));await action('arm',{revision:state.revision});await poll();});
async function execute(spokenId){
  if(executing)return;executing=true;
  try{await action('execute',{revision:state.revision,...(spokenId?{spoken_id:spokenId}:{confirmed:true})});await poll();}
  finally{executing=false;}
}
bind('execute',()=>execute());
bind('end',async()=>{await leave();await action('end');await poll();});
function render(s){
  const host=s.host===s.self;
  $('invite').hidden=!host||!invitation;$('share').hidden=!host||!invitation||!navigator.share;
  $('members').replaceChildren();for(const [name,member] of Object.entries(s.members)){
    const tag=document.createElement('span');tag.className='badge';tag.textContent=name+(name===s.host?uiText(' · 主持人'):'')+(member.active&&Date.now()/1000-member.seen<30?uiText(' · 已加入'):uiText(' · 未连接'));$('members').append(tag);
  }
  const transcript=$('transcript'),nearBottom=transcript.scrollHeight-transcript.scrollTop-transcript.clientHeight<60;
  transcript.replaceChildren();for(const t of s.transcript){const item=document.createElement('div');item.className='utterance';const speaker=document.createElement('small');speaker.textContent=t.speaker;const p=document.createElement('p');p.textContent=t.text;item.append(speaker,p);transcript.append(item);}
  if(!s.transcript.length)transcript.textContent=config.asr?uiText('等待发言转写…'):uiText('豆包转写尚未配置。');if(nearBottom)transcript.scrollTop=transcript.scrollHeight;
  $('plan').textContent=s.plan||uiText('尚未生成方案');$('generate').hidden=!host||s.ended||!!s.dispatch;$('generate').disabled=!config.agent||!s.transcript.length;
  $('end').hidden=!host||s.ended;$('confirmActions').hidden=!s.plan;
  $('arm').hidden=!host||!config.asr||!!s.dispatch||s.ended;$('execute').hidden=!host||!!s.dispatch||s.ended;
  $('version').textContent=uiText('方案版本 ')+s.revision;$('phrase').textContent=s.arm&&s.arm.expires>Date.now()/1000?uiText('请主持人在 60 秒内说：“')+s.arm.phrase+'”':'';
  $('dispatch').textContent=s.dispatch?({sent:uiText('已发送到选定项目，可返回工作台查看任务。'),sending:uiText('正在发送；请勿重复操作。'),uncertain:uiText('发送结果尚不确定。请先到工作台查看是否已创建任务，系统不会自动重复发送。')})[s.dispatch.state]:'';
  if(s.asr_error)status(s.asr_error);if(s.ended){$('join').disabled=true;status(uiText('会议已结束。'));}
}
async function poll(){
  if(!roomId||polling||document.hidden)return;polling=true;
  try{
    const s=await api('/api/meetings/'+roomId+'?after='+cursor);state=s;render(s);
    for(const item of s.signals){
      try{await signal(item.payload);}catch(e){if(joined)status(e.message);}
    }
    cursor=s.cursor;
    if(joined&&s.self===s.host&&Object.entries(s.members).some(([u,m])=>u!==s.self&&m.active&&Date.now()/1000-m.seen<30))await offer();
    if(s.ended){
      if(joined)await leave();
      if(pollTimer){clearInterval(pollTimer);pollTimer=0;}
    }
    if(s.arm&&s.self===s.host&&!s.dispatch&&s.arm.expires>Date.now()/1000){
      const normalize=t=>t.replace(/[\s，。！？,.!?]/g,'');
      const confirmation=s.transcript.find(t=>t.speaker===s.self&&t.at>=s.arm.at&&normalize(t.text)===normalize(s.arm.phrase));
      if(confirmation&&!executing)void execute(confirmation.id).catch(e=>status(e.message));
    }
  }catch(e){if(joined)status(e.message);}
  finally{polling=false;}
}
window.addEventListener('pagehide',()=>{stream?.getTracks().forEach(t=>t.stop());if(joined)fetch(`/api/meetings/${roomId}/leave`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}',keepalive:true}).catch(()=>{});});
(async()=>{
  try{config=await api('/api/meetings/config');
    const missing=[];if(!config.asr)missing.push(uiText('豆包转写未配置'));if(!config.agent)missing.push(uiText('总结 API 未配置'));if(!config.relay)missing.push(uiText('通话中继未配置，跨网络连接可能失败'));
    status(missing.length?missing.join('；'):uiText('语音、转写和总结服务已配置。'));
    if(roomId){showRoom();await poll();}else await projects();
    pollTimer=setInterval(()=>void poll(),1200);
  }catch(e){status(e.message);}
})();
