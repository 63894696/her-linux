"""Inject a lightweight code/diff panel into the os1-her index.html.

The os1-her frontend is vendored as prebuilt dist assets. This patch adds a small
vanilla-JS panel that subscribes to /os1/events snapshots and renders
BUS.codePanel (read/edit). A reopen button restores the panel after closing.
"""
from __future__ import annotations

import os


_START = "<!-- her-code-panel-injected -->"
_END = "<!-- /her-code-panel-injected -->"

_PANEL = _START + r'''
<style>
#her-code-panel{position:fixed;right:12px;bottom:224px;width:min(460px,90vw);
 max-height:min(45vh,calc(100vh - 236px));overflow:auto;background:#fffdf9;border:1px solid #d9b8a8;
 border-radius:12px;box-shadow:0 12px 36px rgba(59,43,37,.25);padding:10px 12px;
 font:13px/1.5 "DM Mono",monospace;color:#3b2b25;z-index:9999;display:none}
#her-code-panel h4{margin:0 0 6px;font-size:12px;letter-spacing:.08em;color:#8c7568}
#her-code-panel pre{margin:0;white-space:pre-wrap;word-break:break-word;
 background:#f7efe9;padding:8px;border-radius:8px;max-height:30vh;overflow:auto}
#her-code-panel .diff-block{border-bottom:1px solid #eadbd2;padding:4px 0}
#her-code-panel .diff-block:last-child{border-bottom:none}
#her-code-panel .diff-line{display:flex;gap:6px;white-space:pre-wrap;word-break:break-word}
#her-code-panel .diff-no{min-width:2.2em;text-align:right;color:#b09a8c;user-select:none}
#her-code-panel .diff-sign{width:1em;user-select:none}
#her-code-panel .diff-old{color:#a9543f}
#her-code-panel .diff-new{color:#4f8ba0}
#her-code-panel .diff-text{flex:1;white-space:pre-wrap;word-break:break-word}
#her-code-panel button{position:absolute;top:6px;right:8px;border:none;
 background:transparent;cursor:pointer;font-size:14px;color:#8c7568}
#her-code-panel-open{position:fixed;right:64px;bottom:82px;width:40px;height:40px;
 border-radius:50%;border:none;background:#8c7568;color:#fff;font-size:18px;
 cursor:pointer;box-shadow:0 8px 24px rgba(59,43,37,.3);z-index:9999;display:none}
</style>
<div id="her-code-panel"><button id="her-cp-close" aria-label="关闭代码面板">x</button>
<h4 id="her-cp-title">代码面板</h4><div id="her-cp-body"></div></div>
<button id="her-code-panel-open" aria-label="显示代码面板">&lt;/&gt;</button>
<script>
(function(){
  var lastAt=0, closed=false;
  var panel=document.getElementById('her-code-panel');
  var openBtn=document.getElementById('her-code-panel-open');
  var title=document.getElementById('her-cp-title');
  var body=document.getElementById('her-cp-body');
  document.getElementById('her-cp-close').addEventListener('click',function(){
    panel.style.display='none'; closed=true; openBtn.style.display=openBtn.dataset.has==='1'?'block':'none';
  });
  openBtn.addEventListener('click',function(){
    panel.style.display='block'; closed=false; openBtn.style.display='none';
  });
  function esc(s){return (s||'').replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];});}
  function render(snap){
    var cp=snap&&snap.codePanel;
    if(!cp||!cp.at||cp.at===lastAt) return;
    lastAt=cp.at;
    title.textContent=(cp.mode==='edit'?'差异: ':'代码: ')+(cp.path||'');
    if(cp.mode==='read'){
      body.innerHTML='<pre>'+esc(cp.content||'')+'</pre>';
    } else if(cp.mode==='edit'){
      function lines(text,cls,sign,start){
        var base=(typeof start==='number'&&start>0)?start:1;
        return String(text||'').split('\n').map(function(line,i){
          return '<div class="diff-line '+cls+'"><span class="diff-no">'+(base+i)+'</span>'+
                 '<span class="diff-sign">'+sign+'</span>'+
                 '<span class="diff-text">'+esc(line)+'</span></div>';
        }).join('');
      }
      var html='';
      (cp.diff||[]).forEach(function(d){
        html+='<div class="diff-block">'+
              lines(d.old,'diff-old','-',d.old_line)+lines(d.new,'diff-new','+',d.new_line)+
              '</div>';
      });
      if(!html) html='<pre>(无差异)</pre>';
      body.innerHTML=html;
    } else {
      body.innerHTML='<pre>'+esc(JSON.stringify(cp))+'</pre>';
    }
    openBtn.dataset.has='1';
    if(!closed){ panel.style.display='block'; openBtn.style.display='none'; }
  }
  function connect(){
    try{
      var proto=location.protocol==='https:'?'wss':'ws';
      var ws=new WebSocket(proto+'://'+location.host+'/os1/events');
      ws.onmessage=function(ev){
        try{
          var snap=JSON.parse(String(ev.data));
          if(snap.type==='snapshot') render(snap);
        }catch(e){}
      };
      ws.onclose=function(){ setTimeout(connect,2500); };
      ws.onerror=function(){ try{ws.close();}catch(e){} };
    }catch(e){ setTimeout(connect,2500); }
  }
  connect();
})();
</script>
''' + _END


def _extract(text: str):
    start = text.find(_START)
    end = text.find(_END)
    if start == -1 or end == -1 or end < start:
        return None
    return start, end + len(_END)


def patch_index(path: str) -> bool:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    old = _extract(text)
    if old is not None:
        start, end = old
        if text[start:end] == _PANEL:
            return False
        text = text[:start] + _PANEL + text[end:]
    else:
        marker = "</body>"
        if marker not in text:
            return False
        text = text.replace(marker, _PANEL + marker, 1)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return True


def main() -> int:
    dist = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "vendor", "os1-her", "apps", "web", "dist")
    if len(__import__("sys").argv) > 1:
        dist = __import__("sys").argv[1]
    idx = os.path.join(dist, "index.html")
    changed = patch_index(idx)
    print("patched" if changed else "already patched or no index")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
