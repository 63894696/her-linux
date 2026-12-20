"""Re-apply the os1-her Web UI speech-interrupt fix to a rebuilt dist bundle.

The os1-her frontend is vendored as prebuilt dist assets only. Rebuilding or
replacing ``apps/web/dist`` overwrites the JS bundle, so this patch is kept in
the repo and re-applied by ``start_ui`` (and can be run manually after a UI
rebuild)::

    python web_ui_patch.py [path/to/dist]

Fixes:
1. ``stopSpeaking`` calls the current audio's ``onended`` handler before
   pausing, so the speaking promise resolves and the UI does not freeze.
2. Clicking "开始说话" while speaking waits up to 1s for the previous turn
   flag to clear instead of returning early.
3. The local state poll keeps running while waiting for a PTT/text response
   (but pauses during audio playback), so server ``listening`` and
   ``thinking`` state changes reach the ring.
4. ``listening`` takes priority over background ``working``, so recording
   shows the listening ring while background jobs keep running.
5. Text/browser replies notify ``/os1/local/playback_done`` only after audio
   playback finishes.  The ``speechSynthesis`` fallback waits for
   ``utterance.onend`` with a length-based timeout.
"""
from __future__ import annotations

import glob
import os
import re
import sys


def _patch_stop_speaking(text: str) -> tuple[str, bool]:
    marker = "/os1/local/interrupt"
    idx = text.find(marker)
    while idx >= 0:
        cb = text.rfind("useCallback)(()=>{", max(0, idx - 800), idx)
        if cb >= 0:
            body_start = text.find("{", cb) + 1
            cancel = text.find("try{speechSynthesis.cancel()}", body_start, idx)
            if cancel >= 0:
                prefix = text[body_start:cancel]
                if "onended?.()" in prefix:
                    return text, False
                m = re.search(r"([A-Za-z_$][\w$]*)\.current", prefix)
                if m:
                    var = m.group(1)
                    new_prefix = (f"let _h={var}.current;if(_h){{{var}.current=null;"
                                  f"try{{_h.onended?.()}}catch{{}}_h.pause()}}")
                    return text[:body_start] + new_prefix + text[cancel:], True
        idx = text.find(marker, idx + 1)
    return text, False


def _patch_chip_wait(text: str) -> tuple[str, bool]:
    marker = "/os1/local/text"
    idx = text.find(marker)
    pattern = re.compile(
        r",([A-Za-z_$][\w$]*)\.current\)\{"
        r"([A-Za-z_$][\w$]*)\.current\?\.\(\);return\}")
    while idx >= 0:
        start = max(0, idx - 700)
        window = text[start:idx]
        if "i<50&&" in window and "setTimeout(q,20)" in window:
            return text, False
        m = None
        for m in pattern.finditer(window):
            pass
        if m:
            var = m.group(1)
            begin = start + m.start()
            end = start + m.end()
            repl = (f",{var}.current){{for(let i=0;i<50&&{var}.current;i++)"
                    f"await new Promise(q=>setTimeout(q,20));if({var}.current)return}}")
            return text[:begin] + repl + text[end:], True
        idx = text.find(marker, idx + 1)
    return text, False


def _patch_state_poll_busy(text: str) -> tuple[str, bool]:
    marker = "/os1/local/state"
    idx = text.find(marker)
    while idx >= 0:
        window = text[max(0, idx - 400):idx]
        if "`speaking`" in window and ".current!==`speaking`" in window:
            return text, False
        m = None
        for m in re.finditer(r"if\(!([A-Za-z_$][\w$]*)\.current\)try\{", window):
            pass
        after = text[idx:idx + 500]
        state_m = re.search(
            r"([A-Za-z_$][\w$]*)\.current=[A-Za-z_$][\w$]*\.agent_state", after)
        if m and state_m:
            busy = m.group(1)
            state_var = state_m.group(1)
            start = max(0, idx - 400) + m.start()
            old = f"if(!{busy}.current)"
            new = f"if(!{busy}.current||{state_var}.current!==`speaking`)"
            if text[start:start + len(old)] == old:
                return text[:start] + new + text[start + len(old):], True
        idx = text.find(marker, idx + 1)
    return text, False


def _patch_ring_order(text: str) -> tuple[str, bool]:
    pattern = re.compile(
        r"([A-Za-z_$][\w$]*)===`thinking`\?`thinking`:"
        r"([A-Za-z_$][\w$]*\.some\(e=>e\.status===`running`\)\?`working`:`listening`)")
    m = pattern.search(text)
    if not m:
        return text, False
    var = m.group(1)
    repl = (f"{var}===`thinking`?`thinking`:"
            f"{var}===`listening`?`listening`:{m.group(2)}")
    return text[:m.start()] + repl + text[m.end():], True


def _patch_playback_done(text: str) -> tuple[str, bool]:
    """文字/浏览器回合音频播完后通知服务器刷新后台告知队列。"""
    changed = False
    if "/os1/local/playback_done" not in text:
        old1 = "await S(await e.json())"
        new1 = ("await S(await e.json());"
                "fetch(`${r}/os1/local/playback_done`,{method:`POST`}).catch(()=>{})")
        if old1 in text:
            text = text.replace(old1, new1, 1)
            changed = True
        old2 = ":await S(t)"
        new2 = (":await S(t);"
                "fetch(`${r}/os1/local/playback_done`,{method:`POST`}).catch(()=>{})")
        if old2 in text:
            text = text.replace(old2, new2, 1)
            changed = True
    return text, changed


def _patch_speech_fallback(text: str) -> tuple[str, bool]:
    """语音合成回退要等 utterance.onend 或超时后再继续，避免提前补播。"""
    changed = False
    old_main = ("else if(e.reply){speechSynthesis.cancel();"
                "let t=new SpeechSynthesisUtterance(e.reply);"
                "t.lang=`zh-CN`,speechSynthesis.speak(t)}")
    new_main = ("else if(e.reply){speechSynthesis.cancel();"
                "let t=new SpeechSynthesisUtterance(e.reply);t.lang=`zh-CN`;"
                "await new Promise(r=>{let i=0,a=()=>{i||(i=1,clearTimeout(o),r())},"
                "o=setTimeout(a,Math.min(6e4,Math.max(4e3,e.reply.length*300+2e3)));"
                "t.onend=a,t.onerror=a;"
                "try{speechSynthesis.speak(t)}catch{a()}})}")
    if old_main in text:
        text = text.replace(old_main, new_main, 1)
        changed = True
    old_panel = ("n.audio_b64)new Audio(`data:${n.mime||`audio/mpeg`};base64,"
                 "${n.audio_b64}`).play().catch(()=>void 0);"
                 "else if(n.reply){let e=new SpeechSynthesisUtterance(n.reply);"
                 "e.lang=`zh-CN`,speechSynthesis.speak(e)}")
    new_panel = ("n.audio_b64){let e=new Audio(`data:${n.mime||`audio/mpeg`};base64,"
                 "${n.audio_b64}`);await new Promise(t=>{e.onended=t,e.onerror=t,"
                 "e.play().catch(t)})}else if(n.reply){let e=new "
                 "SpeechSynthesisUtterance(n.reply);e.lang=`zh-CN`;"
                 "await new Promise(t=>{let i=0,a=()=>{i||(i=1,clearTimeout(o),t())},"
                 "o=setTimeout(a,Math.min(6e4,Math.max(4e3,n.reply.length*300+2e3)));"
                 "e.onend=a,e.onerror=a;"
                 "try{speechSynthesis.speak(e)}catch{a()}})}"
                 "fetch(`/os1/local/playback_done`,{method:`POST`}).catch(()=>void 0);")
    if old_panel in text:
        text = text.replace(old_panel, new_panel, 1)
        changed = True
    return text, changed


def patch_bundle(path: str) -> bool:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    original = text
    text, changed1 = _patch_stop_speaking(text)
    text, changed2 = _patch_chip_wait(text)
    text, changed3 = _patch_state_poll_busy(text)
    text, changed4 = _patch_ring_order(text)
    text, changed5 = _patch_playback_done(text)
    text, changed6 = _patch_speech_fallback(text)
    if text == original:
        return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return bool(changed1 or changed2 or changed3 or changed4 or changed5
                or changed6)


def ensure_web_ui_patched(dist_dir: str) -> list[str]:
    changed: list[str] = []
    pattern = os.path.join(dist_dir, "assets", "index-*.js")
    for path in sorted(glob.glob(pattern)):
        try:
            if patch_bundle(path):
                changed.append(os.path.basename(path))
        except OSError:
            continue
    return changed


def main() -> int:
    if len(sys.argv) > 1:
        dist = sys.argv[1]
    else:
        dist = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "vendor", "os1-her", "apps", "web", "dist")
    changed = ensure_web_ui_patched(dist)
    print("patched: " + ", ".join(changed) if changed else "already patched or no bundle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
