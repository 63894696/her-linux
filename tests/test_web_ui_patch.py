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
        "e===`thinking`?`thinking`:n.some(e=>e.status===`running`)?`working`:`listening`}"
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
    assert "e===`listening`?`listening`:n.some" in text
    assert p.ensure_web_ui_patched(str(tmp_path)) == []
