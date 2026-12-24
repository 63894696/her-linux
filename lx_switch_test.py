import json, subprocess, time, pathlib, urllib.request

CFG = pathlib.Path.home() / '.config/lx-music-desktop/LxDatas'
RESULT_FILE = pathlib.Path('/tmp/lx_source_test_results.txt')

def api(path, method='GET'):
    try:
        req = urllib.request.Request('http://127.0.0.1:23330' + path, method=method)
        return urllib.request.urlopen(req, timeout=10).read().decode()
    except Exception as e:
        return 'ERR %s' % e

def kill_app():
    subprocess.run(['pkill', '-f', '/opt/lx-music-desktop/lx-music-desktop'], check=False)
    time.sleep(3)

def start_app():
    env = {'DISPLAY': ':0', 'HOME': str(pathlib.Path.home()), 'PATH': '/usr/bin:/bin',
           'XDG_RUNTIME_DIR': '/run/user/1000', 'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus'}
    subprocess.Popen(['lx-music-desktop'], env=env, stdout=open('/tmp/lxmusic.log', 'a'), stderr=subprocess.STDOUT)
    time.sleep(15)

def set_source(sid):
    f = CFG / 'config_v2.json'
    d = json.loads(f.read_text(encoding='utf-8'))
    d['setting']['common.apiSource'] = sid
    f.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')

def test_one_source(item):
    name = item.get('name', '?')
    sid = item.get('id')
    print('=== Testing: %s ===' % name, flush=True)
    kill_app()
    set_source(sid)
    start_app()
    # try play
    r = api('/play', 'POST')
    print('  play -> %s' % r, flush=True)
    time.sleep(8)
    st = api('/status')
    print('  status -> %s' % st[:300], flush=True)
    try:
        j = json.loads(st)
        dur = j.get('duration', 0)
        prog = j.get('progress', 0)
        status = j.get('status', '?')
        ok = (status == 'playing' and prog > 0)
    except:
        ok = False
        dur = 0
        prog = 0
        status = 'parse_error'
    result = 'OK' if ok else 'FAIL'
    print('  => %s (duration=%s, progress=%s, status=%s)' % (result, dur, prog, status), flush=True)
    return name, sid, result, dur, prog, status

def main():
    items = json.loads((CFG / 'user_api.json').read_text(encoding='utf-8'))['userApis']
    print('Total sources: %d' % len(items), flush=True)
    results = []
    for item in items:
        name, sid, result, dur, prog, status = test_one_source(item)
        results.append((name, sid, result, dur, prog, status))
    # write results
    lines = []
    lines.append('LX Music Source Test Results')
    lines.append('=' * 60)
    ok_list = [r for r in results if r[2] == 'OK']
    fail_list = [r for r in results if r[2] == 'FAIL']
    lines.append('')
    lines.append('WORKING (%d):' % len(ok_list))
    for r in ok_list:
        lines.append('  %s (duration=%s)' % (r[0], r[3]))
    lines.append('')
    lines.append('FAILING (%d):' % len(fail_list))
    for r in fail_list:
        lines.append('  %s (duration=%s, status=%s)' % (r[0], r[3], r[5]))
    RESULT_FILE.write_text('\n'.join(lines), encoding='utf-8')
    print('\n' + '\n'.join(lines), flush=True)

if __name__ == '__main__':
    main()
