// Browser endpoint for the authenticated records in e2ee.py. Never send a
// workspace path, query, cookie from the device, or plaintext body to the relay.
function encryptedTransport(prefix, secret, lifetime=new AbortController()){
  function active(signal){
    if(lifetime.signal.aborted)throw new DOMException('Locked','AbortError');
    return signal&&AbortSignal.any?AbortSignal.any([signal,lifetime.signal]):signal||lifetime.signal;
  }
  const encoder=new TextEncoder(),decoder=new TextDecoder('utf-8',{fatal:true});
  const info='Work Anywhere Connect/e2ee/v1',max=32*1024*1024,limit=max+16384;
  const panelHosted=()=>waTransport?.hosted===true;
  const encode=text=>encoder.encode(text);
  const invalid=()=>new Error('无法验证设备返回的数据，请检查配对密钥和设备连接');
  const join=(...parts)=>{
    const out=new Uint8Array(parts.reduce((size,part)=>size+part.length,0));
    let offset=0;
    for(const part of parts){out.set(part,offset);offset+=part.length}
    return out;
  };
  function params(kind,n){
    if(n>=2**32)throw invalid();
    const iv=new Uint8Array(12);
    new DataView(iv.buffer).setUint32(8,n);
    return {name:'AES-GCM',iv,additionalData:encode(info+'/'+kind)};
  }
  async function post(path,body,signal){
    const response=await window.fetch(prefix+'/api/e2ee'+path,{
      method:'POST',headers:{'Content-Type':'application/octet-stream'},body,signal:active(signal),
      credentials:'same-origin',cache:'no-store',redirect:'error'
    });
    if(response.status===401){
      location.replace('__WA_BASE__/login');
      throw invalid();
    }
    if(response.status===503)throw Error('设备离线，请在电脑上启动 Connect 后重试');
    if(response.status!==200||response.headers.get('Content-Type')!=='application/octet-stream'){
      await response.body?.cancel();
      throw invalid();
    }
    return response;
  }
  async function exchange(target,init={}){
    const {method='GET',body,signal}=init;
    if(!['GET','POST'].includes(method)||(body!=null&&typeof body!=='string'))throw invalid();
    const header=encode(JSON.stringify({method,target})+'\n'),content=encode(body??'');
    if(header.length>8193||content.length>max)throw Error('请求过大');
    const challenge=await post('/challenge',new Uint8Array(),signal);
    const nonce=new Uint8Array(await challenge.arrayBuffer());
    if(nonce.length!==32)throw invalid();
    const salt=join(nonce,crypto.getRandomValues(new Uint8Array(32)));
    const key=await crypto.subtle.deriveKey({name:'HKDF',hash:'SHA-256',salt,info:encode(info)},
      secret,{name:'AES-GCM',length:256},false,['encrypt','decrypt']);
    const sealed=await crypto.subtle.encrypt(params('request',0),key,join(header,content));
    const response=await post('',join(salt,new Uint8Array(sealed)),signal);
    let sequence=0;
    async function open(kind,frame){
      if(frame.length<16||frame.length>limit)throw invalid();
      try{
        return new Uint8Array(await crypto.subtle.decrypt(params(kind,++sequence),key,frame));
      }catch{throw invalid()}
    }
    return {response,open};
  }
  function inner(url){
    if(!url.startsWith(prefix+'/api/'))throw invalid();
    return url.slice(prefix.length);
  }
  async function request(url,init={}){
    init={...init,signal:active(init.signal)};
    // Only these account operations live on the portal. Block unknown APIs,
    // including hosted-only features and requests for another device.
    if(['auth/session','auth/logout','devices','preferences/avatar'].some(p=>url==='__WA_BASE__/api/'+p)){
      return window.fetch(url,{...init,redirect:'error'});
    }
    if(panelHosted() && (
      (init.method||'GET')==='GET'&&['/api/push/key','/api/inbox/sealed','/api/inbox/sealed/summary'].includes(url) ||
      init.method==='POST'&&(/^\/api\/inbox\/[a-f0-9-]{36}\/(?:read|delete)$/.test(url)||
        ['/api/push/subscribe','/api/push/unsubscribe','/api/inbox/sealed'].includes(url)))){
      if(url==='/api/inbox/sealed'&&init.method==='POST'){
        const packet=JSON.parse(init.body);
        if(!packet||Object.keys(packet).sort().join(',')!=='request_id,sealed,to'||
           typeof packet.to!=='string'||typeof packet.sealed!=='string'||typeof packet.request_id!=='string'||
           !/^[a-f0-9]{32}$/.test(packet.request_id)||!/^[A-Za-z0-9_-]{39,87419}$/.test(packet.sealed))throw invalid();
      }
      return window.fetch(url,{...init,redirect:'error',cache:'no-store'});
    }
    const target=inner(url);
    const {response,open}=await exchange(target,init);
    const data=await open('response',new Uint8Array(await response.arrayBuffer()));
    const split=data.indexOf(10);
    if(split<0||split>256)throw invalid();
    const {status,mime}=JSON.parse(decoder.decode(data.subarray(0,split)));
    if(!Number.isInteger(status)||!(status>=200&&status<300||status>=400&&status<600)||
       !['application/json','application/octet-stream','application/pdf','image/jpeg','image/png','image/webp','image/gif'].includes(mime))throw invalid();
    const bytes=data.subarray(split+1);
    if(bytes.length>max||mime==='application/pdf'&&decoder.decode(bytes.subarray(0,5))!=='%PDF-')throw invalid();
    const headers={'Content-Type':mime};
    // The outer response deliberately has no filename or disposition.
    if(status===200&&(init.method||'GET')==='GET'){
      const resource=new URL(url,location.origin);
      if(resource.pathname.endsWith('/pdf')){
        if(mime!=='application/pdf')throw invalid();
        headers['Content-Disposition']=resource.searchParams.get('download')==='1'?'attachment':'inline';
      }else if(resource.pathname.endsWith('/download')||resource.pathname.includes('/attachments/')){
        if(mime==='application/octet-stream')headers['Content-Disposition']='attachment';
        else if(!mime.startsWith('image/'))throw invalid();
      }
    }
    return new Response(status===204||status===205?null:bytes,{status,headers});
  }

  // Each length-prefixed record contains one authenticated SSE line. The
  // device also authenticates stream open and EOF. Never deliver partial lines.
  async function* records(body){
    const reader=body.getReader(),size=new Uint8Array(4);
    let pending=size,used=0;
    try{
      while(true){
        const {value,done}=await reader.read();
        if(done)throw invalid();
        let offset=0;
        while(offset<value.length){
          const n=Math.min(value.length-offset,pending.length-used);
          pending.set(value.subarray(offset,offset+n),used);
          used+=n;offset+=n;
          if(used!==pending.length)continue;
          used=0;
          if(pending===size){
            const length=new DataView(size.buffer).getUint32(0);
            if(length<16||length>limit)throw invalid();
            pending=new Uint8Array(length);
          }else{
            yield pending;
            pending=size;
          }
        }
      }
    }finally{await reader.cancel().catch(()=>{})}
  }
  class Events extends EventTarget{
    constructor(url){
      super();
      this.controller=new AbortController();
      this.readyState=0;
      if(lifetime.signal.aborted){this.close();return}
      lifetime.signal.addEventListener('abort',()=>this.close(),{once:true,signal:this.controller.signal});
      window.addEventListener('pagehide',()=>this.close(),{once:true,signal:this.controller.signal});
      this.read(url).catch(()=>{}).finally(()=>{
        // WebKit can cancel fetch before pagehide. Dispatch on a later task,
        // like native EventSource, to avoid reconnecting a departing page.
        setTimeout(()=>{
          if(this.readyState===2)return;
          this.close();
          if(!document.hidden)this.onerror?.(new Event('error'));
        },300);
      });
    }
    close(){this.readyState=2;this.controller.abort()}
    async read(url){
      const {signal}=this.controller;
      const {response,open}=await exchange(inner(url),{signal});
      let type='',data=[];
      for await(const frame of records(response.body)){
        const line=await open(this.readyState===0?'open':'line',frame);
        if(signal.aborted)return;
        if(this.readyState===0){
          if(line.length)throw invalid();
          this.readyState=1;
          this.onopen?.(new Event('open'));
          continue;
        }
        if(!line.length)return;
        for(const field of decoder.decode(line).replace(/\r?\n$/,'').split(/\r?\n/)){
          if(!field){
            if(data.length)this.dispatchEvent(new MessageEvent(type||'message',{data:data.join('\n')}));
            type='';data=[];
          }else if(field.startsWith('data:'))data.push(field.slice(5).replace(/^ /,''));
          else if(field.startsWith('event:'))type=field.slice(6).trim();
        }
      }
    }
  }
  const images=new WeakMap();
  async function image(img,url){
    const prev=images.get(img);
    if(prev){prev.controller.abort();prev.release?.()}
    const controller=new AbortController();
    const record={controller,release:null};
    images.set(img,record);
    try{
      const response=await request(url,{signal:controller.signal});
      if(!response.ok||!response.headers.get('Content-Type').startsWith('image/'))throw invalid();
      const blob=await response.blob();
      if(controller.signal.aborted)return;
      const source=URL.createObjectURL(blob);
      let released=false;
      const release=()=>{
        if(released)return;
        released=true;
        URL.revokeObjectURL(source);
        img.removeEventListener('load',release);
        img.removeEventListener('error',release);
      };
      record.release=release;
      img.loading='eager';
      img.addEventListener('load',release);
      img.addEventListener('error',release);
      img.src=source;
      setTimeout(()=>{if(!img.isConnected)release()},30000);
    }catch{if(!controller.signal.aborted)img.dispatchEvent(new Event('error'))}
  }
  // The draft store has to survive navigation. Isolate its local encryption
  // from the transport, and bind each stored field to its device and draft.
  let draftKey;
  async function draftField(meta,field,data,write){
    const key=await (draftKey??=crypto.subtle.deriveKey({
      name:'HKDF',hash:'SHA-256',salt:encode(prefix),info:encode('Work Anywhere/draft/v1')
    },secret,{name:'AES-GCM',length:256},false,['encrypt','decrypt']));
    const additionalData=encode(JSON.stringify([meta.key,meta.kind,meta.type,meta.size,meta.sha256,field]));
    if(write){
      const iv=crypto.getRandomValues(new Uint8Array(12));
      const sealed=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData},key,data);
      return join(iv,new Uint8Array(sealed));
    }
    if(!(data instanceof Uint8Array)||data.length<28)throw invalid();
    return crypto.subtle.decrypt({name:'AES-GCM',iv:data.subarray(0,12),additionalData},key,data.subarray(12));
  }
  async function protectDraft(meta,file){
    const name=await draftField(meta,'name',encode(meta.name),true);
    const body=await draftField(meta,'body',await file.arrayBuffer(),true);
    return {record:{...meta,name,sealed:1},body};
  }
  async function draftMetadata(record){
    if(record?.sealed!==1)return record; // Preserve pre-upgrade unsent originals.
    return {...record,name:decoder.decode(await draftField(record,'name',record.name,false))};
  }
  async function draftBody(record,body){
    if(record?.sealed!==1)return body;
    return new Blob([await draftField(record,'body',body,false)],{type:record.type});
  }
  return {request,Events,image,encrypted:true,protectDraft,draftMetadata,draftBody,
    lock:()=>lifetime.abort(),peer:(path,key)=>encryptedTransport(path,key,lifetime)};
}
