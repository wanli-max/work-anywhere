"""Authenticated intake form; public keys only, no automatic privilege grants."""
import base64
import json
import os
import struct
import time
from pathlib import Path

PAGE = Path(__file__).with_name('chenfeng-onboarding.html')
DEST = Path('/var/lib/voiceide/onboarding/chenfeng.json')

def validate(data):
    if not isinstance(data, dict): raise ValueError('表单格式无效')
    key=data.get('public_key','').strip()
    if len(key)>2048 or '\n' in key or 'PRIVATE KEY' in key: raise ValueError('只能提交一行 SSH 公钥，不能提交私钥')
    parts=key.split()
    if len(parts)<2 or parts[0]!='ssh-ed25519': raise ValueError('请提交以 ssh-ed25519 开头的公钥')
    try:
        raw=base64.b64decode(parts[1],validate=True)
        assert raw[:4]==struct.pack('>I',11) and raw[4:15]==b'ssh-ed25519' and raw[15:19]==struct.pack('>I',32) and len(raw)==51
    except Exception: raise ValueError('Ed25519 公钥格式无效，请粘贴完整 .pub 文件内容')
    device=data.get('device','');note=data.get('note','');ready=data.get('ready')
    if not isinstance(device,str) or not 1<=len(device.strip())<=80 or ready not in ('yes','no') or not isinstance(note,str) or len(note)>1000: raise ValueError('请检查电脑名称和登录状态')
    return {'device':device.strip(),'ready':ready,'public_key':key,'note':note,'platform':'macOS','submitted_at':int(time.time())}

def handle(handler,path,post=False):
    if path not in ('/onboarding/chenfeng','/api/onboarding/chenfeng'): return False
    workspace=handler.workspace()
    if not workspace or workspace[0] not in ('陈峰','lipengwan267'):
        handler.send_json(403,{'error':'请使用陈峰的账号登录后填写'});return True
    if not post and path=='/onboarding/chenfeng':
        handler._write_body(200,'text/html; charset=utf-8',PAGE.read_bytes());return True
    if not post or path!='/api/onboarding/chenfeng':
        handler.send_json(405,{'error':'Method not allowed'});return True
    if handler.headers.get('Origin') not in (None,'https://996.oridock.com'):
        handler.send_json(403,{'error':'Invalid origin'});return True
    if handler.headers.get('Content-Type','').split(';')[0]!='application/json':
        handler.send_json(415,{'error':'JSON required'});return True
    try:
        length=int(handler.headers.get('Content-Length','0'))
        if not 1<=length<=8192: raise ValueError('表单内容过长')
        data=validate(json.loads(handler.rfile.read(length)))
    except (ValueError,TypeError,AttributeError):
        handler.send_json(400,{'error':'请填写有效的电脑名称、登录状态和完整 Ed25519 公钥；不要提交私钥'});return True
    DEST.parent.mkdir(parents=True,exist_ok=True)
    temporary=DEST.with_name('chenfeng-'+os.urandom(8).hex()+'.tmp')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as f: json.dump(data,f,ensure_ascii=False)
    os.replace(temporary,DEST)
    handler.send_json(200,{'ok':True});return True
