"""后台进程、Git 只读、HTML 生成的冒烟测试。"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo


@pytest.fixture(autouse=True)
def clean_bg(monkeypatch):
    monkeypatch.setattr(vo, "_UI_ACTIVE", {"on": False})
    with vo._BG_LOCK:
        vo._BG_PROCS.clear()
    yield
    vo._bg_cleanup()
    with vo._BG_LOCK:
        vo._BG_PROCS.clear()


def test_start_read_stop_process():
    out = vo.t_start_process("echo hello && sleep 0.2")
    assert "已启动后台进程" in out
    pid = out.split()[1]
    for _ in range(20):
        text = vo.t_read_process(pid)
        if "hello" in text:
            break
        time.sleep(0.1)
    assert "hello" in vo.t_read_process(pid)
    vo.t_stop_process(pid)
    assert "没有后台进程" in vo.t_list_processes() or pid in vo.t_list_processes()


def test_list_processes_empty():
    assert vo.t_list_processes() == "没有后台进程"


def test_git_status_in_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.txt").write_text("x")
    out = vo.t_git_status(str(repo))
    assert "a.txt" in out or "??" in out
    assert "fatal" not in out.lower()


def test_git_log_empty_repo(tmp_path):
    repo = tmp_path / "repo2"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    out = vo.t_git_log(str(repo), count=3)
    assert isinstance(out, str)


def test_write_html(tmp_path):
    path = tmp_path / "out.html"
    out = vo.t_write_html(str(path), "标题", "<p>body</p>")
    assert "已生成 HTML" in out
    content = path.read_text(encoding="utf-8")
    assert "<title>标题</title>" in content
    assert "<p>body</p>" in content


def test_write_html_creates_parent(tmp_path):
    path = tmp_path / "sub" / "deep.html"
    vo.t_write_html(str(path), "T", "b")
    assert path.exists()


def test_process_rejects_dangerous():
    out = vo.t_start_process("rm -rf /")
    assert "拒绝执行" in out


def test_start_process_cwd(tmp_path):
    out = vo.t_start_process("pwd", cwd=str(tmp_path))
    assert "已启动后台进程" in out
    pid = out.split()[1]
    for _ in range(20):
        text = vo.t_read_process(pid)
        if str(tmp_path) in text:
            break
        time.sleep(0.1)
    assert str(tmp_path) in vo.t_read_process(pid)
    vo.t_stop_process(pid)


def test_process_partial_output():
    out = vo.t_start_process("printf 'partial-no-newline'")
    assert "已启动后台进程" in out
    pid = out.split()[1]
    for _ in range(20):
        text = vo.t_read_process(pid)
        if "partial-no-newline" in text:
            break
        time.sleep(0.1)
    assert "partial-no-newline" in vo.t_read_process(pid)
    vo.t_stop_process(pid)


def test_process_concurrency_limit():
    ids = []
    for _ in range(8):
        out = vo.t_start_process("sleep 5")
        assert "已启动后台进程" in out
        ids.append(out.split()[1])
    out = vo.t_start_process("echo x")
    assert "已达上限" in out
    for pid in ids:
        vo.t_stop_process(pid)


def test_git_commit_requires_confirm(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    (repo / "a.txt").write_text("x")
    out = vo.t_git_commit("msg", cwd=str(repo), confirm=False)
    assert "confirm=true" in out


def test_git_commit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    (repo / "a.txt").write_text("x")
    out = vo.t_git_commit("hello commit", cwd=str(repo), confirm=True)
    assert "hello commit" in out or "file changed" in out.lower()
    log = vo.t_git_log(cwd=str(repo), count=3)
    assert "hello commit" in log


def test_git_diff(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.txt").write_text("x")
    out = vo.t_git_diff(str(repo))
    assert isinstance(out, str)


def test_open_file_missing(tmp_path):
    out = vo.t_open_file(str(tmp_path / "missing.html"))
    assert "文件不存在" in out


def test_apply_patch_single_file(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("hello\n", encoding="utf-8")
    patch = """--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-hello
+world
"""
    out = vo.t_apply_patch(patch, cwd=str(tmp_path))
    assert "patching file a.txt" in out
    assert path.read_text(encoding="utf-8") == "world\n"


def test_apply_patch_multi_file(tmp_path):
    (tmp_path / "a.txt").write_text("foo\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("bar\n", encoding="utf-8")
    patch = """--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-foo
+baz
--- a/b.txt
+++ b/b.txt
@@ -1 +1 @@
-bar
+qux
"""
    out = vo.t_apply_patch(patch, cwd=str(tmp_path))
    assert "a.txt" in out and "b.txt" in out
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "baz\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "qux\n"


def test_apply_patch_dry_run(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("hello\n", encoding="utf-8")
    patch = """--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-hello
+world
"""
    out = vo.t_apply_patch(patch, cwd=str(tmp_path), dry_run=True)
    assert "预检查通过" in out
    assert path.read_text(encoding="utf-8") == "hello\n"


def test_apply_patch_rejects_traversal(tmp_path):
    patch = """--- a/../x.txt
+++ b/../x.txt
@@ -1 +1 @@
-a
+b
"""
    out = vo.t_apply_patch(patch, cwd=str(tmp_path))
    assert "拒绝" in out


def test_apply_patch_invalid(tmp_path):
    out = vo.t_apply_patch("not a patch", cwd=str(tmp_path))
    assert "预检查失败" in out or "失败" in out


def test_apply_patch_runner_dispatch(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("hello\n", encoding="utf-8")
    patch = """--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-hello
+world
"""
    import json
    out = vo.t_mcp_call("apply_patch", json.dumps({"patch_text": patch, "cwd": str(tmp_path)}))
    assert "patching file a.txt" in out
    assert path.read_text(encoding="utf-8") == "world\n"


def test_apply_patch_rejects_index_escape(tmp_path):
    patch = "Index: ../secret.txt\n--- a/../secret.txt\n+++ b/../secret.txt\n@@ -1 +1 @@\n-a\n+b\n"
    out = vo.t_apply_patch(patch, cwd=str(tmp_path))
    assert "拒绝" in out


def test_edit_file_json(tmp_path):
    path = tmp_path / "e.txt"
    path.write_text("a\nb\n", encoding="utf-8")
    import json
    out = vo.t_edit_file(str(path), json.dumps([{"old": "b", "new": "B"}]))
    assert "已编辑 1 处" in out
    assert path.read_text(encoding="utf-8") == "a\nB\n"


def test_tree(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.py").write_text("x", encoding="utf-8")
    out = vo.t_tree(str(tmp_path), max_depth=2)
    assert "sub/" in out
    assert "x.py" in out


def test_run_tests_pytest(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    out = vo.t_run_tests(cwd=str(tmp_path))
    assert "通过" in out or "exit=0" in out


def test_git_branch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    out = vo.t_git_branch(cwd=str(repo))
    assert isinstance(out, str)


def test_process_stats_and_stdin():
    out = vo.t_start_process("cat")
    pid = out.split()[1]
    import time
    time.sleep(0.2)
    assert "已向" in vo.t_send_process_input(pid, "hello")
    time.sleep(0.2)
    assert pid in vo.t_process_stats(pid)
    vo.t_stop_process(pid)


def test_write_html_markdown(tmp_path):
    path = tmp_path / "m.html"
    out = vo.t_write_html(str(path), "T", "# hi\n\n- item", markdown=True)
    assert "已生成 HTML" in out
    assert "<li>" in path.read_text(encoding="utf-8")


def test_edit_file_edge_cases(tmp_path):
    path = tmp_path / "e.txt"
    path.write_text("a\na\n", encoding="utf-8")
    import json
    assert "edits 为空" in vo.t_edit_file(str(path), "[]")
    assert "JSON" in vo.t_edit_file(str(path), "{bad")
    assert "未找到" in vo.t_edit_file(str(path), json.dumps([{"old": "zzz", "new": "x"}]))
    out = vo.t_edit_file(str(path), json.dumps([{"old": "a", "new": "b", "all": True}]))
    assert "已编辑 1 处" in out
    assert path.read_text(encoding="utf-8") == "b\nb\n"
    assert "文件不存在" in vo.t_edit_file(str(tmp_path / "nope.txt"), "[]")


def test_tree_edge_cases(tmp_path):
    assert "目录不存在" in vo.t_tree(str(tmp_path / "nope"))
    assert vo.t_tree(str(tmp_path), max_depth=0).startswith(str(tmp_path))


def test_copy_move_delete_edge_cases(tmp_path):
    src = tmp_path / "s.txt"
    src.write_text("hi", encoding="utf-8")
    dst = tmp_path / "d.txt"
    assert "目标已存在" in vo.t_copy_file(str(src), str(dst)) if False else vo.t_copy_file(str(src), str(dst)) == f"已复制：{src} -> {dst}"
    dst.write_text("old", encoding="utf-8")
    assert "目标已存在" in vo.t_copy_file(str(src), str(dst))
    assert "相同" in vo.t_copy_file(str(src), str(src))
    assert "源不存在" in vo.t_move_file(str(tmp_path / "nope"), str(dst))
    assert "需要 confirm=true" in vo.t_delete_file(str(src))
    assert "路径不存在" in vo.t_delete_file(str(tmp_path / "nope"), confirm=True)


def test_run_tests_edge_cases(tmp_path):
    assert "目录不存在" in vo.t_run_tests(cwd=str(tmp_path / "nope"))
    (tmp_path / "x.py").write_text("pass\n", encoding="utf-8")
    out = vo.t_run_tests(cwd=str(tmp_path), command="python3 -c 'print(123)'")
    assert "123" in out


def test_process_edge_cases():
    assert "目录不存在" in vo.t_start_process("echo hi", cwd="/no/such/dir")
    assert "拒绝执行" in vo.t_start_process("rm -rf /")
    out = vo.t_start_process("echo hi", timeout_seconds=10, idle_timeout_seconds=10)
    pid = out.split()[1]
    import time
    time.sleep(0.3)
    assert pid in vo.t_read_process(pid)
    assert "没有进程" in vo.t_send_process_input("p999", "x")
    assert "没有进程" in vo.t_process_stats("p999")
    vo.t_stop_process(pid)


def test_preview_missing(tmp_path):
    assert "文件不存在" in vo.t_preview_file(str(tmp_path / "nope.html"))


def test_git_non_repo(tmp_path):
    out = vo.t_git_status(str(tmp_path))
    assert isinstance(out, str)
    assert "不是 git" in out or "git 仓库" in out or "fatal" in out.lower()
    assert "需要 confirm=true" in vo.t_git_checkout("main", cwd=str(tmp_path), confirm=False)
    assert "需要 confirm=true" in vo.t_git_revert("HEAD", cwd=str(tmp_path), confirm=False)


def test_write_html_plain(tmp_path):
    path = tmp_path / "p.html"
    vo.t_write_html(str(path), "T", "<p>x</p>")
    content = path.read_text(encoding="utf-8")
    assert "<p>x</p>" in content
    assert "<li>" not in content


def test_read_file_encoding(tmp_path):
    path = tmp_path / "g.txt"
    path.write_text("你好", encoding="gbk")
    out = vo.t_read_file(str(path))
    assert "你好" in out


def test_process_log_persistence(tmp_path):
    log = tmp_path / "p.log"
    out = vo.t_start_process("echo persisted", log_path=str(log))
    pid = out.split()[1]
    import time
    time.sleep(0.3)
    assert log.exists()
    assert "persisted" in log.read_text(encoding="utf-8")
    vo.t_stop_process(pid)


def test_binary_file_roundtrip(tmp_path):
    import base64
    data = b"\x00\x01\x02abc"
    b64 = base64.b64encode(data).decode("ascii")
    path = tmp_path / "b.bin"
    out = vo.t_write_binary_file(str(path), b64)
    assert "已写入二进制文件" in out
    out2 = vo.t_read_binary_file(str(path))
    assert "base64=" in out2
    assert base64.b64decode(out2.split("base64=", 1)[1]) == data
    assert "目标已存在" in vo.t_write_binary_file(str(path), b64)
    assert "base64 解码失败" in vo.t_write_binary_file(str(tmp_path / "x.bin"), "!!!")


def test_archive_rejects_zip_slip(tmp_path):
    import zipfile
    z = tmp_path / "bad.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../evil.txt", "x")
    dest = tmp_path / "out"
    out = vo.t_archive("extract", str(z), dest=str(dest))
    assert "拒绝解压" in out
    assert not (tmp_path / "evil.txt").exists()


def test_archive_rejects_tar_symlink(tmp_path):
    import tarfile, io
    t = tmp_path / "bad.tar"
    with tarfile.open(t, "w") as tf:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info, io.BytesIO(b""))
    dest = tmp_path / "out"
    out = vo.t_archive("extract", str(t), dest=str(dest))
    assert "拒绝解压" in out


def test_sqlite_query_readonly(tmp_path):
    import sqlite3, json
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t(name) VALUES ('alice')")
    conn.commit()
    conn.close()
    assert '"alice"' in vo.t_sqlite_query(str(db), "SELECT name FROM t")
    assert "仅允许只读" in vo.t_sqlite_query(str(db), "DELETE FROM t")
    assert "数据库不存在" in vo.t_sqlite_query(str(tmp_path / "no.db"), "SELECT 1")


def test_process_env_and_stats(tmp_path):
    out = vo.t_start_process("echo $FOO; sleep 5", env='{"FOO":"bar"}')
    assert "已启动后台进程" in out
    pid = out.split()[1]
    import time
    for _ in range(20):
        text = vo.t_read_process(pid)
        if "bar" in text:
            break
        time.sleep(0.1)
    assert "bar" in vo.t_read_process(pid)
    assert pid in vo.t_process_stats(pid)
    vo.t_stop_process(pid)


def test_process_restore(tmp_path):
    out = vo.t_start_process("sleep 5")
    pid = out.split()[1]
    import time
    time.sleep(0.2)
    # persist already happened; simulate crash by clearing in-memory registry
    with vo._BG_LOCK:
        saved = dict(vo._BG_PROCS)
        vo._BG_PROCS.clear()
    vo._bg_restore()
    assert pid in vo._BG_PROCS
    assert "运行中(已恢复)" in vo.t_list_processes() or pid in vo.t_list_processes()
    vo.t_stop_process(pid)
    with vo._BG_LOCK:
        vo._BG_PROCS.clear()


def test_git_worktree_list(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    out = vo.t_git_worktree("list", path=str(repo))
    assert isinstance(out, str)
    assert str(repo) in out or "worktree" in out.lower() or "/" in out


def test_network_check_refused():
    out = vo.t_network_check("127.0.0.1", port=1, timeout=1)
    assert "连接失败" in out or "超时" in out or "refused" in out.lower()


def test_http_request_local(tmp_path):
    import sys
    py = sys.executable if os.name == "nt" else "python3"
    out = vo.t_start_process(f'"{py}" -m http.server 8199 --bind 127.0.0.1', cwd=str(tmp_path))
    pid = out.split()[1]
    import time
    (tmp_path / "a.txt").write_text("hello")
    resp = ""
    for _ in range(50):
        time.sleep(0.1)
        resp = vo.t_http_request("http://127.0.0.1:8199/a.txt")
        if "hello" in resp:
            break
    assert "hello" in resp
    vo.t_stop_process(pid)


def test_tar_extract_normal(tmp_path):
    import tarfile
    src = tmp_path / "a.txt"
    src.write_text("hi", encoding="utf-8")
    t = tmp_path / "t.tar"
    with tarfile.open(t, "w") as tf:
        tf.add(src, arcname="a.txt")
    dest = tmp_path / "out"
    out = vo.t_archive("extract", str(t), dest=str(dest))
    assert "已解压到" in out
    assert (dest / "a.txt").read_text(encoding="utf-8") == "hi"


def test_http_request_error(tmp_path):
    import sys
    py = sys.executable if os.name == "nt" else "python3"
    out = vo.t_start_process(f'"{py}" -m http.server 8201 --bind 127.0.0.1', cwd=str(tmp_path))
    pid = out.split()[1]
    import time
    resp = ""
    for _ in range(50):
        time.sleep(0.1)
        resp = vo.t_http_request("http://127.0.0.1:8201/nope.txt")
        if "HTTP 404" in resp:
            break
    assert "HTTP 404" in resp
    vo.t_stop_process(pid)


def test_process_recovery_across_restart(tmp_path):
    orig_registry = vo._BG_REGISTRY_FILE
    reg = tmp_path / "registry.json"
    vo._BG_REGISTRY_FILE = str(reg)
    try:
        if reg.exists():
            reg.unlink()
        out = vo.t_start_process("sleep 20")
        pid = out.split()[1]
        import time
        time.sleep(0.2)
        assert reg.exists()
        import subprocess, sys
        script = tmp_path / "recover.py"
        script.write_text(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import voice_orchestrator as vo\n"
            "vo._BG_REGISTRY_FILE = %r\n"
            "with vo._BG_LOCK:\n"
            "    vo._BG_PROCS.clear()\n"
            "vo._bg_restore()\n"
            "print(vo.t_list_processes())\n"
            % (vo.HERE, str(reg)),
            encoding="utf-8",
        )
        res = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30)
        assert pid in (res.stdout + res.stderr)
        vo.t_stop_process(pid)
    finally:
        vo._BG_REGISTRY_FILE = orig_registry


def test_binary_offset_and_append(tmp_path):
    import base64
    data = b"abcdef"
    b64 = base64.b64encode(data).decode("ascii")
    path = tmp_path / "b.bin"
    vo.t_write_binary_file(str(path), b64, overwrite=True)
    out = vo.t_read_binary_file(str(path), offset=2, max_bytes=2)
    assert "偏移=2" in out
    assert "读取=2" in out
    vo.t_write_binary_file(str(path), base64.b64encode(b"XY").decode("ascii"), append=True)
    assert path.read_bytes() == b"abcdefXY"


def test_binary_size_limit(tmp_path):
    import base64
    data = os.urandom(20) if False else b"x" * 20
    b64 = base64.b64encode(data).decode("ascii")
    path = tmp_path / "c.bin"
    vo.t_write_binary_file(str(path), b64, overwrite=True)
    out = vo.t_read_binary_file(str(path), max_bytes=5)
    assert "读取=5" in out


def test_process_prunes_stale_entries():
    with vo._BG_LOCK:
        vo._BG_PROCS["p999"] = {
            "proc": None, "pid": 999999, "command": "sleep 1", "cwd": "",
            "started": 0, "last_output": 0, "log_path": "", "timeout": 0,
            "idle_timeout": 0,
        }
    out = vo.t_start_process("echo hi")
    assert "p999" not in vo.t_list_processes()
    pid = out.split()[1]
    vo.t_stop_process(pid)


def test_process_restore_skips_dead_pid(tmp_path):
    import json
    orig = vo._BG_REGISTRY_FILE
    reg = tmp_path / "registry.json"
    vo._BG_REGISTRY_FILE = str(reg)
    try:
        reg.write_text(json.dumps([{
            "key": "p777", "pid": 999999, "command": "sleep 1", "cwd": "",
            "log_path": "", "started": 0, "timeout": 0, "idle_timeout": 0,
        }]), encoding="utf-8")
        with vo._BG_LOCK:
            vo._BG_PROCS.clear()
        vo._bg_restore()
        assert "p777" not in vo._BG_PROCS
    finally:
        vo._BG_REGISTRY_FILE = orig


def test_process_restore_skips_reused_pid(tmp_path):
    import json, os
    orig = vo._BG_REGISTRY_FILE
    reg = tmp_path / "registry.json"
    vo._BG_REGISTRY_FILE = str(reg)
    try:
        reg.write_text(json.dumps([{
            "key": "p778", "pid": os.getpid(), "command": "sleep 1", "cwd": "",
            "log_path": "", "started": 0, "timeout": 0, "idle_timeout": 0,
            "pid_start": "definitely-not-the-real-start-token",
        }]), encoding="utf-8")
        with vo._BG_LOCK:
            vo._BG_PROCS.clear()
        vo._bg_restore()
        assert "p778" not in vo._BG_PROCS
    finally:
        vo._BG_REGISTRY_FILE = orig


def test_process_prune_removes_dead_entries():
    with vo._BG_LOCK:
        vo._BG_PROCS["p888"] = {
            "proc": None, "pid": 999999, "command": "sleep 1", "cwd": "",
            "started": 0, "last_output": 0, "log_path": "", "timeout": 0,
            "idle_timeout": 0,
        }
        vo._bg_prune_finished_locked()
    assert "p888" not in vo._BG_PROCS


def test_pid_running_current_and_dead():
    import os
    assert vo._pid_running(os.getpid()) is True
    assert vo._pid_running(999999) is False


def test_pid_running_treats_zombie_as_not_running(monkeypatch):
    monkeypatch.setattr(vo, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(vo, "_pid_state", lambda pid: "Z")
    assert vo._pid_running(1234) is False


def test_orphan_cleanup_kills_registered_process(tmp_path):
    import json, subprocess, time, os
    orig = vo._BG_REGISTRY_FILE
    reg = tmp_path / "registry.json"
    vo._BG_REGISTRY_FILE = str(reg)
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        reg.write_text(json.dumps([{
            "key": "porphan", "pid": proc.pid, "command": "sleep 30", "cwd": "",
            "log_path": "", "started": 0, "timeout": 0, "idle_timeout": 0,
        }]), encoding="utf-8")
        vo._bg_cleanup_orphans()
        time.sleep(0.2)
        assert proc.poll() is not None
        assert not reg.exists()
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        vo._BG_REGISTRY_FILE = orig


def test_http_download_integration(tmp_path):
    src = tmp_path / "src.txt"
    src.write_text("hello")
    dest = tmp_path / "dst.txt"
    out = vo.t_http_download(src.as_uri(), str(dest))
    assert "已下载" in out
    assert dest.read_text() == "hello"


def test_path_safety_blocks_outside_allowed():
    out = vo.t_delete_file("/etc/hostname", confirm=True)
    assert "不在允许范围内" in out


def test_service_status_runs():
    out = vo.t_service_status()
    assert "service=" in out
    assert "bg_entries=" in out


def test_http_download_retry_failure(tmp_path):
    dest = tmp_path / "fail.html"
    out = vo.t_http_download("http://127.0.0.1:1/nope", str(dest), retries=1, timeout=1)
    assert "下载失败" in out
    assert not dest.exists()


def test_orphan_cleanup_skips_pid_start_mismatch(tmp_path):
    import json, subprocess, time, os
    orig = vo._BG_REGISTRY_FILE
    reg = tmp_path / "registry.json"
    vo._BG_REGISTRY_FILE = str(reg)
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        reg.write_text(json.dumps([{
            "key": "pmismatch", "pid": proc.pid, "command": "sleep 30", "cwd": "",
            "log_path": "", "started": 0, "timeout": 0, "idle_timeout": 0,
            "pid_start": "not-the-real-token",
        }]), encoding="utf-8")
        vo._bg_cleanup_orphans()
        time.sleep(0.2)
        assert proc.poll() is None
        assert not reg.exists()
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        vo._BG_REGISTRY_FILE = orig


def _start_http_server(handler_cls):
    import http.server, socketserver, threading
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def test_http_download_headers(tmp_path):
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("X-Test") == "abc":
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(400)
                self.end_headers()
        def log_request(self, *a):
            pass

    httpd = _start_http_server(H)
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/hdr"
        dest = tmp_path / "hdr.txt"
        out = vo.t_http_download(url, str(dest), headers={"X-Test": "abc"}, retries=1, timeout=5)
        assert "已下载" in out
        assert dest.read_bytes() == b"ok"
    finally:
        httpd.shutdown()


def test_http_download_resume(tmp_path):
    import http.server

    CONTENT = b"hello world"

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0])
                body = CONTENT[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(CONTENT)-1}/{len(CONTENT)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(CONTENT)))
                self.end_headers()
                self.wfile.write(CONTENT)
        def log_request(self, *a):
            pass

    httpd = _start_http_server(H)
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/data"
        dest = tmp_path / "resume.bin"
        dest.write_bytes(CONTENT[:5])
        out = vo.t_http_download(url, str(dest), resume=True, retries=1, timeout=5)
        assert "已下载" in out
        assert dest.read_bytes() == CONTENT
    finally:
        httpd.shutdown()


def test_resume_failure_keeps_partial(tmp_path):
    dest = tmp_path / "partial.bin"
    dest.write_bytes(b"abc")
    out = vo.t_http_download("http://127.0.0.1:1/nope", str(dest), resume=True, retries=1, timeout=1)
    assert "下载失败" in out
    assert dest.exists()
    assert dest.read_bytes() == b"abc"


def test_path_policy_add_remove(tmp_path):
    import os
    orig_run = vo.RUN_DIR
    vo.RUN_DIR = str(tmp_path / "run")
    os.makedirs(vo.RUN_DIR, exist_ok=True)
    try:
        d = tmp_path / "extra"
        d.mkdir()
        rp = os.path.realpath(str(d))
        assert "已添加" in vo.t_path_policy("add", str(d))
        assert rp in vo._allowed_roots()
        f = d / "x.txt"
        assert vo._check_path(str(f)) is None
        assert "已移除" in vo.t_path_policy("remove", str(d))
        assert rp not in vo._allowed_roots()
        out = vo.t_path_policy("list")
        assert "允许根目录" in out
    finally:
        vo.RUN_DIR = orig_run


def test_http_download_max_bytes_and_sha(tmp_path):
    import http.server, hashlib
    CONTENT = b"hello world"

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)
        def log_request(self, *a):
            pass

    httpd = None
    import socketserver, threading
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/x"
        dest = tmp_path / "small.bin"
        out = vo.t_http_download(url, str(dest), max_bytes=5, retries=1, timeout=5)
        assert "下载失败" in out or "超过大小" in out
        assert not dest.exists()
        # sha mismatch
        dest2 = tmp_path / "sha.bin"
        good = hashlib.sha256(CONTENT).hexdigest()
        out2 = vo.t_http_download(url, str(dest2), sha256="0" * 64, retries=1, timeout=5)
        assert "校验失败" in out2
        assert not dest2.exists()
        # correct sha succeeds
        dest3 = tmp_path / "shaok.bin"
        out3 = vo.t_http_download(url, str(dest3), sha256=good, retries=1, timeout=5)
        assert "已下载" in out3
        assert dest3.read_bytes() == CONTENT
    finally:
        httpd.shutdown()


def test_http_download_resume_server_ignores_range(tmp_path):
    import http.server, socketserver, threading
    CONTENT = b"hello world"

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # Always return full content, ignore Range
            self.send_response(200)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)
        def log_request(self, *a):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/x"
        dest = tmp_path / "partial.bin"
        dest.write_bytes(CONTENT[:5])
        out = vo.t_http_download(url, str(dest), resume=True, retries=1, timeout=5)
        assert "已下载" in out
        assert dest.read_bytes() == CONTENT
    finally:
        httpd.shutdown()


def test_path_policy_edge_cases(tmp_path):
    import os
    orig_run = vo.RUN_DIR
    orig_env = os.environ.get("HER_ALLOWED_PATHS")
    vo.RUN_DIR = str(tmp_path / "run")
    os.makedirs(vo.RUN_DIR, exist_ok=True)
    try:
        d = tmp_path / "extra"
        d.mkdir()
        # invalid add
        assert "目录不存在" in vo.t_path_policy("add", str(tmp_path / "nope"))
        # remove missing
        assert "不在列表中" in vo.t_path_policy("remove", str(d))
        # env mode read-only
        os.environ["HER_ALLOWED_PATHS"] = str(tmp_path)
        assert "不能通过工具修改" in vo.t_path_policy("add", str(d))
        out = vo.t_path_policy("list")
        assert "env (HER_ALLOWED_PATHS)" in out
    finally:
        vo.RUN_DIR = orig_run
        if orig_env is None:
            os.environ.pop("HER_ALLOWED_PATHS", None)
        else:
            os.environ["HER_ALLOWED_PATHS"] = orig_env


def test_process_start_read_stop():
    out = vo.t_start_process("sleep 5", cwd=".")
    assert "已启动" in out or "进程" in out
    # extract id? Use first token? t_start_process returns "已启动进程 p1" maybe. parse
    import re
    m = re.search(r"p\d+", out)
    assert m
    pid = m.group(0)
    r = vo.t_read_process(pid)
    assert pid in r
    s = vo.t_stop_process(pid)
    assert "已停止" in s or "停止" in s or "没有" in s


def test_path_policy_integration_with_file_tools(tmp_path):
    import os
    orig_run = vo.RUN_DIR
    vo.RUN_DIR = str(tmp_path / "run")
    os.makedirs(vo.RUN_DIR, exist_ok=True)
    try:
        d = tmp_path / "extra"
        d.mkdir()
        assert "已添加" in vo.t_path_policy("add", str(d))
        f = d / "note.txt"
        assert vo.t_write_file(str(f), "hi") == "已写入" or "写入" in vo.t_write_file(str(f), "hi")
        assert vo._check_path(str(f)) is None
        assert "已移除" in vo.t_path_policy("remove", str(d))
        # after removal, path may still be allowed via /tmp default, so only check registry
        assert str(os.path.realpath(str(d))) not in vo._allowed_roots()
    finally:
        vo.RUN_DIR = orig_run


def test_resume_download_integration_checksum(tmp_path):
    import http.server, socketserver, threading, hashlib
    CONTENT = b"abcdefghijklmnopqrstuvwxyz"

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0])
                body = CONTENT[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(CONTENT)-1}/{len(CONTENT)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(CONTENT)))
                self.end_headers()
                self.wfile.write(CONTENT)
        def log_request(self, *a):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/f"
        dest = tmp_path / "resume2.bin"
        dest.write_bytes(CONTENT[:10])
        good = hashlib.sha256(CONTENT).hexdigest()
        out = vo.t_http_download(url, str(dest), resume=True, sha256=good, retries=1, timeout=5)
        assert "已下载" in out
        assert dest.read_bytes() == CONTENT
    finally:
        httpd.shutdown()


def test_git_merge_fast_forward(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("a", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=repo, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "checkout", "-b", "feature"], cwd=repo, check=True, capture_output=True)
    (repo / "b.txt").write_text("b", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feature"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "checkout", branch], cwd=repo, check=True, capture_output=True)
    out = vo.t_git_merge("feature", cwd=str(repo), confirm=True)
    assert "conflict" not in out.lower() and "冲突" not in out
    assert (repo / "b.txt").exists()


def test_process_health_reports_alive(tmp_path):
    import re
    out = vo.t_start_process("sleep 5", cwd=".")
    m = re.search(r"p\d+", out)
    assert m
    pid = m.group(0)
    try:
        h = vo.t_process_health(pid)
        assert "alive=True" in h
    finally:
        vo.t_stop_process(pid)

def test_read_file_offset_and_truncation_hint(tmp_path):
    path = tmp_path / "long.txt"
    path.write_text("0123456789" * 100, encoding="utf-8")
    first = vo.t_read_file(str(path), offset=0, max_chars=500)
    assert "内容已截断" in first
    assert "offset=500" in first
    second = vo.t_read_file(str(path), offset=500, max_chars=500)
    assert "内容已截断" not in second
    assert second == "0123456789" * 50
