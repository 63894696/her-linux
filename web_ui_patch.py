"""Re-apply the os1-her Web UI speech-interrupt fix to a rebuilt dist bundle.

The os1-her frontend is vendored as prebuilt dist assets only. Rebuilding or
replacing ``apps/web/dist`` overwrites the JS bundle, so this patch is kept in
the repo and re-applied by ``start_ui`` (and can be run manually after a UI
rebuild)::

    python web_ui_patch.py [path/to/dist]

Fixes:
0. Keep the section pages aligned with the deployed setup: Edge neural voice
   descriptions, VNC cloud desktop label, Linux local-computer wording, real
   connector page labels.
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
   playback finishes.  When the server returns no audio, stay silent: do not
   use the browser ``speechSynthesis`` fallback (its Chinese voice reads
   nonsense on Linux).
6. Local state ``idle`` shows ``待命`` with a dim ring, and ``listening`` draws
   a spinning ring, so it is clear when the app is waiting for speech.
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
        m = pattern.search(window)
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
        m = re.search(r"if\(!([A-Za-z_$][\w$]*)\.current\)try\{", window)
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


def _patch_listening_ring(text: str) -> tuple[str, bool]:
    """待命与聆听区分开，聆听时画转圈的圆环。"""
    changed = False
    new_ol = (
        "function ol(e,t,n){return t===`asleep`?`asleep`:"
        "e===`speaking`?`speaking`:e===`thinking`?`thinking`:"
        "e===`listening`?`listening`:"
        "e===`idle`?(n.some(e=>e.status===`running`)?`working`:`idle`):"
        "n.some(e=>e.status===`running`)?`working`:`listening`}")
    m = re.search(r"function ol\(e,t,n\)\{return [^}]*\}", text)
    if m and m.group(0) != new_ol:
        text = text[:m.start()] + new_ol + text[m.end():]
        changed = True
    old_label = "let s={asleep:`休眠`,listening:`聆听中`"
    new_label = "let s={idle:`待命`,asleep:`休眠`,listening:`聆听中`"
    if old_label in text:
        text = text.replace(old_label, new_label, 1)
        changed = True
    old_dim = "let e=(1-d)*(n===`asleep`?.35:1)"
    new_dim = "let e=(1-d)*(n===`asleep`||n===`idle`?.35:1)"
    if old_dim in text:
        text = text.replace(old_dim, new_dim, 1)
        changed = True
    old_width = "lineWidth=n===`asleep`?1.2:2.4"
    new_width = "lineWidth=n===`asleep`||n===`idle`?1.2:2.4"
    if old_width in text:
        text = text.replace(old_width, new_width, 1)
        changed = True
    old_arc = ("n===`working`){let e=m*2.2;"
               "t.arc(r,o,a,e,e+Math.PI*1.55)}"
               "else t.arc(r,o,a,0,Math.PI*2)")
    new_arc = ("(n===`working`||n===`listening`)){let e=m*2.2;"
               "t.arc(r,o,a,e,e+Math.PI*1.55)}"
               "else t.arc(r,o,a,0,Math.PI*2)")
    if old_arc in text:
        text = text.replace(old_arc, new_arc, 1)
        changed = True
    return text, changed


def _patch_speech_fallback(text: str) -> tuple[str, bool]:
    """无音频时保持静音并取消残留朗读，不用浏览器 speechSynthesis 乱读。"""
    changed = False
    main_new = "else if(e.reply){speechSynthesis.cancel()}"
    main_old = [
        "else if(e.reply){speechSynthesis.cancel();"
        "let t=new SpeechSynthesisUtterance(e.reply);t.lang=`zh-CN`;"
        "await new Promise(r=>{let i=0,a=()=>{i||(i=1,clearTimeout(o),r())},"
        "o=setTimeout(a,Math.min(6e4,Math.max(4e3,e.reply.length*300+2e3)));"
        "t.onend=a,t.onerror=a;"
        "try{speechSynthesis.speak(t)}catch{a()}})}",
        "else if(e.reply){speechSynthesis.cancel();"
        "let t=new SpeechSynthesisUtterance(e.reply);"
        "t.lang=`zh-CN`,speechSynthesis.speak(t)}",
    ]
    for old_main in main_old:
        if old_main in text:
            text = text.replace(old_main, main_new, 1)
            changed = True
            break
    audio_part = ("n.audio_b64){let e=new Audio(`data:${n.mime||`audio/mpeg`};base64,"
                  "${n.audio_b64}`);await new Promise(t=>{e.onended=t,e.onerror=t,"
                  "e.play().catch(t)})}")
    panel_new = (audio_part + "else if(n.reply){speechSynthesis.cancel()}"
                 "fetch(`/os1/local/playback_done`,{method:`POST`}).catch(()=>void 0);")
    panel_old = [
        audio_part + "else if(n.reply){}"
        "fetch(`/os1/local/playback_done`,{method:`POST`}).catch(()=>void 0);",
        audio_part + "else if(n.reply){let e=new "
        "SpeechSynthesisUtterance(n.reply);e.lang=`zh-CN`;"
        "await new Promise(t=>{let i=0,a=()=>{i||(i=1,clearTimeout(o),t())},"
        "o=setTimeout(a,Math.min(6e4,Math.max(4e3,n.reply.length*300+2e3)));"
        "e.onend=a,e.onerror=a;"
        "try{speechSynthesis.speak(e)}catch{a()}})}"
        "fetch(`/os1/local/playback_done`,{method:`POST`}).catch(()=>void 0);",
        "n.audio_b64)new Audio(`data:${n.mime||`audio/mpeg`};base64,"
        "${n.audio_b64}`).play().catch(()=>void 0);"
        "else if(n.reply){let e=new SpeechSynthesisUtterance(n.reply);"
        "e.lang=`zh-CN`,speechSynthesis.speak(e)}",
    ]
    for old_panel in panel_old:
        if old_panel in text:
            text = text.replace(old_panel, panel_new, 1)
            changed = True
            break
    return text, changed


def _patch_pages_current(text: str) -> tuple[str, bool, list[str]]:
    """各栏目页面文案对齐当前实际部署：Edge 语音、VNC 云端、本机 Linux、本机服务。"""
    pairs = [
        ("温暖 · 不急 · Fish Drama 3",
         "温暖女声 · Edge 神经语音（晓晓）"),
        ("明亮 · 活泼 · Fish Drama 3",
         "活泼女声 · Edge 神经语音（晓伊）"),
        ("稳重 · 平静 · Fish Drama 3",
         "稳重男声 · Edge 神经语音（云希）"),
        ("children:`温暖度 / 表现力`", "children:`表现力（未接入）`"),
        ("value:e.temperature,onChange:e=>t({temperature:Number(e.target.value)})",
         "value:70,disabled:!0"),
        ("10 · 她自己的电脑 · Orgo 云端",
         "10 · 她自己的电脑 · 云端桌面（VNC）"),
        ("她的夜间研究、定时任务和已完成任务会自动显示在这里。",
         "最近的云端操作和语音会话会显示在这里。"),
        ("09 · 你的电脑 · Cua 驱动（受限）",
         "09 · 你的电脑 · 本机受限（Linux）"),
        ("Samantha 还没动过你的电脑。她总是优先用 Composio 和她自己的云端电脑，并且每次操作前都会询问。",
         "还没有本机操作记录。她优先用本机工具和自己的云端桌面，并且每次操作前都会询问。"),
        ("全局急停：说“让我来开”或按 ⌘⇧Esc",
         "全局急停：说“让我来开”"),
        ("出站认证隧道 · 不暴露本地端口",
         "本机受限模式 · 每次操作前确认"),
        ("13 · 连接器 · Composio", "13 · 连接器"),
        ("规则修改立即生效。已启用 Composio 防火墙。",
         "连接状态来自本机服务。"),
        ("Composio 尚未连接 ${e}。", "暂不支持在页面内连接 ${e}。"),
    ]
    changed = False
    missing: list[str] = []
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new, 1)
            changed = True
        elif new not in text:
            missing.append(old)
    return text, changed, missing


def _patch_auto_toggle(text: str) -> tuple[str, bool]:
    """在完全访问按钮旁增加全自动模式开关，调用 /os1/auto。"""
    if "os1/auto" in text or "自动模式:开" in text:
        return text, False
    changed = False
    # 默认状态增加 auto 字段
    old_state = "full_access:!1};"
    new_state = "full_access:!1,auto:!1};"
    if old_state in text:
        text = text.replace(old_state, new_state, 1)
        changed = True
    # 定位完全访问按钮块
    marker = "完全访问:开"
    idx = text.find(marker)
    if idx < 0:
        return text, changed
    start = text.rfind("(0,f.jsx)(`button`", 0, idx)
    if start < 0:
        return text, changed
    end = text.find("`})]", start)
    if end < 0:
        return text, changed
    full_block = text[start:end + 4]  # button + trailing ]
    button_only = full_block[:-1]  # drop trailing ]
    auto_button = (button_only
                   .replace("s.full_access", "s.auto")
                   .replace("/os1/full_access", "/os1/auto")
                   .replace("完全访问 已开启", "自动模式 已开启")
                   .replace("完全访问 已关闭", "自动模式 已关闭")
                   .replace("完全访问:开", "自动模式:开")
                   .replace("完全访问:关", "自动模式:关")
                   .replace("bottom:12,right:12", "bottom:44,right:12"))
    new_block = button_only + "," + auto_button + "]"
    text = text[:start] + new_block + text[end + 4:]
    changed = True
    return text, changed


def _patch_control_layout(text: str) -> tuple[str, bool]:
    """把右下角控件分层摆放，避免文字输入按钮挡住权限开关。"""
    changed = False
    pairs = [
        ("style:{position:`fixed`,right:18,bottom:18,zIndex:60,width:44,height:44",
         "style:{position:`fixed`,right:12,bottom:80,zIndex:60,width:44,height:44"),
        ("style:{position:`fixed`,right:18,bottom:74,zIndex:60,width:`min(440px, 88vw)`",
         "style:{position:`fixed`,right:12,bottom:132,zIndex:60,width:`min(440px, 88vw)`"),
    ]
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new, 1)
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
    text, changed7 = _patch_listening_ring(text)
    text, changed5 = _patch_playback_done(text)
    text, changed6 = _patch_speech_fallback(text)
    text, changed8, missing8 = _patch_pages_current(text)
    text, changed9 = _patch_auto_toggle(text)
    text, changed10 = _patch_control_layout(text)
    if text == original:
        return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return bool(changed1 or changed2 or changed3 or changed4 or changed5
                or changed6 or changed7 or changed8 or changed9 or changed10)


WEB_PATCH_MISSING: list[str] = []


def ensure_web_ui_patched(dist_dir: str) -> list[str]:
    global WEB_PATCH_MISSING
    changed: list[str] = []
    missing_all: list[str] = []
    pattern = os.path.join(dist_dir, "assets", "index-*.js")
    for path in sorted(glob.glob(pattern)):
        try:
            before = open(path, "r", encoding="utf-8", errors="replace").read()
            text = before
            # dry-run missing detection on original bundle
            try:
                _, _, miss = _patch_pages_current(text)
                missing_all.extend(miss)
            except Exception:  # noqa: BLE001
                pass
            if patch_bundle(path):
                changed.append(os.path.basename(path))
        except OSError:
            continue
    WEB_PATCH_MISSING = sorted(set(missing_all))
    return changed


def web_patch_status(dist_dir: str) -> dict:
    """Return which page patches are missing from the current bundle (dry run)."""
    missing_all: list[str] = []
    pattern = os.path.join(dist_dir, "assets", "index-*.js")
    for path in sorted(glob.glob(pattern)):
        try:
            text = open(path, "r", encoding="utf-8", errors="replace").read()
            _, _, miss = _patch_pages_current(text)
            missing_all.extend(miss)
        except OSError:
            continue
    return {"missing": sorted(set(missing_all)),
            "checked": True}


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
