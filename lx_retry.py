import json, subprocess, time, pathlib, urllib.request
CFG = pathlib.Path.home()/'.config/lx-music-desktop/LxDatas'
def api(p,t=8):
    try: return urllib.request.urlopen('http://127.0.0.1:23330'+p,timeout=t).read().decode()
    except Exception as e: return 'ERR %s'%e
items=json.loads((CFG/'user_api.json').read_text(encoding='utf-8'))['userApis']
want={'长青SVIP音源','幻音音源','聚合API接口 (CF)','ChangQing源','Fish源','HuanYin源','HYW源','QDY源'}
for it in items:
    if it['name'] not in want: continue
    subprocess.run(['pkill','-f','/opt/lx-music-desktop/lx-music-desktop'],check=False); time.sleep(2)
    f=CFG/'config_v2.json'; d=json.loads(f.read_text(encoding='utf-8')); d['setting']['common.apiSource']=it['id']
    f.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8')
    env={'DISPLAY':':0','HOME':str(pathlib.Path.home()),'PATH':'/usr/bin:/bin','XDG_RUNTIME_DIR':'/run/user/1000','DBUS_SESSION_BUS_ADDRESS':'unix:path=/run/user/1000/bus'}
    subprocess.Popen(['lx-music-desktop'],env=env,stdout=open('/tmp/lxmusic.log','a'),stderr=subprocess.STDOUT)
    time.sleep(14)
    api('/play'); time.sleep(4); api('/play'); time.sleep(10)
    st=api('/status')
    try:
        j=json.loads(st); r='%s dur=%.0f prog=%.1f'%(j['status'],j['duration'],j['progress'])
    except Exception: r=st[:80]
    print('===',it['name'],'|',r,flush=True)
