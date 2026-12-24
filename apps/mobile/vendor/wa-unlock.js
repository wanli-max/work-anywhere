// Keep the original application inert (including cache hydration and polling)
// until a key has been verified by the bound device.
let waTransport;
(async()=>{
  const id='__WA_DEVICE_ID__',prefix='__WA_BASE__/d/'+id,mode='__WA_E2EE__';
  const pin='wa:'+id+':encrypted',el=id=>document.getElementById(id);
  const panel=el('waPair'),button=el('waLock'),form=el('waPairForm'),status=el('waPairStatus');
  if(document.documentElement.lang!=='zh-CN'){
    uiText.applyLabels(panel);
    if(panel.dataset.device)el('waPairTitle').textContent=uiText('解锁设备')+' '+panel.dataset.device;
  }
  const forget='wa:forget:'+id,forgetAll='wa:forget:all';
  const safeGet=k=>{try{return localStorage.getItem(k)}catch{return null}};
  const safeSet=(k,v)=>{try{localStorage.setItem(k,v)}catch{}};
  const revision=()=>[safeGet(forget),safeGet(forgetAll)].join('/');
  let localRevision=revision();
  let locked=false;
  function lock(){
    if(locked)return;
    locked=true;
    waTransport?.lock?.();
    document.documentElement.hidden=true;
    document.title='Work Anywhere';
    if(!window.frameElement)location.reload();
  }
  function launch(transport){
    waTransport=transport;
    if(transport.encrypted){
      if(locked||localRevision!==revision())return lock();
      transport.hosted=Boolean(panel.dataset.device);
      // A parent owns the lifetime of its embedded panes.
      if(!window.frameElement){
        window.addEventListener('storage',event=>{
          if(!event.key||event.key===forget||event.key===forgetAll)return lock();
          if(event.key.startsWith('wa:forget:'))el('activityDialog')?.close();
        });
        // A document restored from the back/forward cache must reauthenticate
        // before any message, modal or attachment becomes visible again.
        window.addEventListener('pagehide',event=>{
          transport.lock();
          if(event.persisted){
            document.documentElement.hidden=true;
            document.title='Work Anywhere';
          }
        });
        window.addEventListener('pageshow',event=>{
          if(event.persisted||localRevision!==revision())lock();
        });
        document.addEventListener('visibilitychange',()=>{
          if(!document.hidden&&localRevision!==revision())lock();
        });
        try{indexedDB.deleteDatabase('workanywhere-'+id)}catch{}
      }
      // Only the catalog and last-reply reads can cross the current device boundary.
      // Re-read the saved key so forgetting a peer takes effect on the next refresh.
      transport.readPeer=async(device,path,signal)=>{
        if(!device.encrypted||device.id===id||!/^[a-f0-9]{24}$/.test(device.id)||
           !/^\/api\/codex\/(?:projects\?tasks=1|threads\/[0-9a-f-]{36}\?limit=1&queue=separate)$/.test(path))throw Error();
        const key=await connectPairing(device.id).catch(()=>null);
        const locked=()=>Object.assign(Error('Locked'),{locked:true});
        if(!key)throw locked();
        const other='__WA_BASE__/d/'+device.id,peer=transport.peer(other,key);
        const proof=await peer.request(other+'/api/e2ee/verify',{signal}).then(r=>r.ok?r.json():null).catch(()=>null);
        if(proof?.verified!==true||transport.hosted&&(!device.device||proof.device!==device.device||proof.active!==true))throw locked();
        return peer.request(other+path,{signal});
      };
    }
    panel.remove();
    document.documentElement.removeAttribute('data-wa-locked');
    if(transport.encrypted){
      window.waPrivatePane={id,transport};
      button.hidden=false;
      button.onclick=async()=>{
        if(!confirm(uiText('浏览器和这台电脑之间已启用端到端加密。忘记本地密钥并锁定此页？')))return;
        try{await connectPairing(id,null)}
        catch{alert(uiText('无法清除保存的密钥，请清除站点数据。'));return}
        lock();
      };
    }
    const source=el('waWorkspace'),script=document.createElement('script');
    script.textContent=source.textContent;
    source.replaceWith(script);
  }
  if(mode!=='required'&&mode!=='legacy'){
    window.waBootRecovery?.ready();
    panel.hidden=false;
    form.querySelector('button').disabled=true;
    status.textContent=uiText('当前中继尚未支持此版本的工作台，请先更新中继服务。');
    return;
  }
  if(mode==='legacy'&&!safeGet(pin)){
    window.addEventListener('storage',event=>{
      if(event.key===pin&&event.newValue)location.reload();
    });
    launch({request:window.fetch.bind(window),Events:window.EventSource,image:(img,url)=>{img.src=url}});
    return;
  }
  window.waBootRecovery?.ready();
  safeSet(pin,'1');
  const parentPane=window.frameElement?.waPane&&window.parent.waPrivatePane;
  if(parentPane?.id===id){launch(parentPane.transport);return}
  document.title='Work Anywhere';
  document.documentElement.setAttribute('data-wa-locked','');
  panel.hidden=false;
  const submit=form.querySelector('button'),field=el('waPairSecret');
  if(!crypto.subtle||!window.isSecureContext){
    status.textContent=uiText('此浏览器无法使用安全加密，请通过 HTTPS 在新版浏览器中打开。');
    submit.disabled=true;
    return;
  }
  async function verify(key,remember=null){
    const channel=encryptedTransport(prefix,key);
    const cancel=new AbortController(),timeout=setTimeout(()=>cancel.abort(),20000);
    try{
      const proof=await channel.request(prefix+'/api/e2ee/verify',{signal:cancel.signal});
      const result=await proof.json();
      if(!proof.ok||result.verified!==true)throw Error();
      const device=panel.dataset.device;
      if(device&&result.device!==device)throw Error();
      if(device&&result.active!==true){
        status.textContent=uiText('设备')+' '+device+' '+uiText('验证成功。尚未启用加密，请在该电脑上确认切换后再解锁。');
        el('waPairCommand').textContent='~/.local/bin/workanywhere-e2ee enable';
        if(remember)await connectPairing(id,key);
        submit.textContent=uiText('重新检查');
        field.required=false;
        form.onsubmit=event=>{event.preventDefault();location.reload()};
        return;
      }
    }catch(error){
      status.textContent=error.message?.includes('设备离线')?uiText(error.message):uiText('验证失败，请检查电脑连接和配对密钥。');
      return;
    }finally{clearTimeout(timeout)}
    if(remember===false){
      // No key was saved when the user chose a one-tab session. A previously
      // remembered key (e.g. after rotation) must be explicitly removed.
      try{
        if(await connectPairing(id)){
          await connectPairing(id,null);
          localRevision=revision();
        }
      }catch{if(!el('waRemember').disabled){status.textContent=uiText('无法清除保存的密钥，请清除站点数据。');return}}
    }
    if(remember){
      try{await connectPairing(id,key)}
      catch{status.textContent=uiText('无法保存密钥，请取消勾选后重试。');return}
    }
    launch(channel);
  }
  form.onsubmit=async event=>{
    event.preventDefault();
    if(submit.disabled)return;
    submit.disabled=true;
    status.textContent='';
    const text=field.value.trim();
    field.value='';
    try{
      if(!/^[A-Za-z0-9_-]{43}$/.test(text))throw Error();
      const base64=text.replace(/-/g,'+').replace(/_/g,'/')+'=';
      const binary=atob(base64);
      if(btoa(binary)!==base64)throw Error();
      const raw=Uint8Array.from(binary,ch=>ch.charCodeAt(0));
      const key=await crypto.subtle.importKey('raw',raw,'HKDF',false,['deriveKey']);
      raw.fill(0);
      await verify(key,el('waRemember').checked);
    }catch{status.textContent=uiText('请输入电脑上显示的 43 位配对密钥。')}
    finally{submit.disabled=false}
  };
  submit.disabled=true;
  try{
    const cached=await connectPairing(id);
    if(cached)await verify(cached);
  }catch{el('waRemember').disabled=true}
  finally{submit.disabled=false}
})();
