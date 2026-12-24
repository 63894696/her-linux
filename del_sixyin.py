import json, pathlib, shutil
p = pathlib.Path.home() / '.config/lx-music-desktop/LxDatas/user_api.json'
shutil.copy2(p, p.with_name('user_api.json.bak_before_del'))
d = json.loads(p.read_text(encoding='utf-8'))
before = len(d['userApis'])
d['userApis'] = [i for i in d['userApis'] if '六音' not in (i.get('name') or '')]
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
print(before, '->', len(d['userApis']))
print([i['name'] for i in d['userApis']])
