"""Focused tests for re-applying the os1-her speech-interrupt patch."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import web_ui_patch as p


def _bundle() -> str:
    return (
        "x=(0,l.useCallback)(()=>{d.current?.pause(),d.current=null;"
        "try{speechSynthesis.cancel()}catch{}if(e.localMode){"
        "fetch(`${t}/os1/local/interrupt`,{method:`POST`})}},[]),"
        "C=(0,l.useCallback)(async t=>{if(e.localMode){"
        "if(s.current===`speaking`&&x(),c.current){u.current?.();return}"
        "fetch(`${r}/os1/local/text`,{method:`POST`})}}),"
        "i=async()=>{if(!c.current)try{let e=await fetch(`${r}/os1/local/state`);"
        "s.current=i.agent_state??`listening`,n(e=>({...e,agentState:i.agent_state}))}catch{}},"
        "function ol(e,t,n){return t===`asleep`?`asleep`:e===`speaking`?`speaking`:"
        "e===`thinking`?`thinking`:n.some(e=>e.status===`running`)?`working`:`listening`},"
        "let s={asleep:`休眠`,listening:`聆听中`}[r],"
        "q=(()=>{let e=(1-d)*(n===`asleep`?.35:1),"
        "i=n===`listening`?1+u*.12:1,w=n===`asleep`?1.2:2.4;"
        "t.lineWidth=n===`asleep`?1.2:2.4;"
        "if(t.beginPath(),n===`working`){let e=m*2.2;"
        "t.arc(r,o,a,e,e+Math.PI*1.55)}else t.arc(r,o,a,0,Math.PI*2)})()"
    )


def test_patch_bundle_and_idempotent(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    path = assets / "index-abc123.js"
    path.write_text(_bundle(), encoding="utf-8")
    assert p.ensure_web_ui_patched(str(tmp_path)) == ["index-abc123.js"]
    text = path.read_text(encoding="utf-8")
    assert "_h.onended?.()" in text
    assert "i<50&&c.current" in text
    assert "u.current?.()" not in text
    assert "if(!c.current||s.current!==`speaking`)" in text
    assert "e===`listening`?`listening`:e===`idle`?" in text
    assert "e===`idle`?(n.some(e=>e.status===`running`)?`working`:`idle`)" in text
    assert "idle:`待命`" in text
    assert "(n===`working`||n===`listening`)){" in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []


def test_patch_speech_fallback_stays_silent(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    path = assets / "index-abc123.js"
    path.write_text(
        "S=(0,l.useCallback)(async e=>{if(e.text){}else if(e.reply){"
        "speechSynthesis.cancel();let t=new SpeechSynthesisUtterance(e.reply);"
        "t.lang=`zh-CN`,speechSynthesis.speak(t)}},[]),"
        "u=async()=>{if(x,n.audio_b64)new Audio(`data:${n.mime||`audio/mpeg`};base64,"
        "${n.audio_b64}`).play().catch(()=>void 0);else if(n.reply){let e=new "
        "SpeechSynthesisUtterance(n.reply);e.lang=`zh-CN`,speechSynthesis.speak(e)}",
        encoding="utf-8")
    assert p.ensure_web_ui_patched(str(tmp_path)) == ["index-abc123.js"]
    text = path.read_text(encoding="utf-8")
    assert "speechSynthesis.speak" not in text
    assert "else if(e.reply){speechSynthesis.cancel()}" in text
    assert "else if(n.reply){speechSynthesis.cancel()}" in text
    assert "else if(n.reply){}" not in text
    assert "/os1/local/playback_done" in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []


def test_patch_pages_reflect_current_setup(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    path = assets / "index-abc123.js"
    path.write_text(
        "温暖 · 不急 · Fish Drama 3;明亮 · 活泼 · Fish Drama 3;"
        "稳重 · 平静 · Fish Drama 3;children:`温暖度 / 表现力`;"
        "value:e.temperature,onChange:e=>t({temperature:Number(e.target.value)});"
        "10 · 她自己的电脑 · Orgo 云端;"
        "她的夜间研究、定时任务和已完成任务会自动显示在这里。;"
        "09 · 你的电脑 · Cua 驱动（受限）;"
        "Samantha 还没动过你的电脑。她总是优先用 Composio 和她自己的云端电脑，并且每次操作前都会询问。;"
        "全局急停：说“让我来开”或按 ⌘⇧Esc;出站认证隧道 · 不暴露本地端口;"
        "13 · 连接器 · Composio;规则修改立即生效。已启用 Composio 防火墙。;"
        "Composio 尚未连接 ${e}。",
        encoding="utf-8")
    assert p.ensure_web_ui_patched(str(tmp_path)) == ["index-abc123.js"]
    text = path.read_text(encoding="utf-8")
    assert "Fish Drama 3" not in text
    assert "Edge 神经语音（晓晓）" in text
    assert "value:70,disabled:!0" in text
    assert "Orgo 云端" not in text
    assert "云端桌面（VNC）" in text
    assert "本机受限（Linux）" in text
    assert "⌘⇧Esc" not in text
    assert "13 · 连接器 · Composio" not in text
    assert "Composio 尚未连接" not in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []


def test_patch_control_layout_positions(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    path = assets / "index-abc123.js"
    path.write_text(
        "style:{position:`fixed`,right:18,bottom:18,zIndex:60,width:44,height:44};"
        "style:{position:`fixed`,right:18,bottom:74,zIndex:60,width:`min(440px, 88vw)`}",
        encoding="utf-8",
    )
    assert p.ensure_web_ui_patched(str(tmp_path)) == ["index-abc123.js"]
    text = path.read_text(encoding="utf-8")
    assert "right:12,bottom:80,zIndex:60,width:44,height:44" in text
    assert "right:12,bottom:132,zIndex:60,width:`min(440px, 88vw)`" in text
    assert "right:18,bottom:18" not in text
    assert "right:18,bottom:74" not in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []


def test_patch_speech_fallback_removes_previous_await_patch(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    path = assets / "index-abc123.js"
    path.write_text(
        "S=async e=>{else if(e.reply){speechSynthesis.cancel();"
        "let t=new SpeechSynthesisUtterance(e.reply);t.lang=`zh-CN`;"
        "await new Promise(r=>{let i=0,a=()=>{i||(i=1,clearTimeout(o),r())},"
        "o=setTimeout(a,Math.min(6e4,Math.max(4e3,e.reply.length*300+2e3)));"
        "t.onend=a,t.onerror=a;"
        "try{speechSynthesis.speak(t)}catch{a()}})}}",
        encoding="utf-8")
    assert p.ensure_web_ui_patched(str(tmp_path)) == ["index-abc123.js"]
    text = path.read_text(encoding="utf-8")
    assert "speechSynthesis.speak" not in text
    assert "else if(e.reply){speechSynthesis.cancel()}" in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []
