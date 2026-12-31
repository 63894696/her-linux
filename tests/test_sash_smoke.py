"""sash_memory 冒烟测试：模块可导入且 compress 可用。

背景：曾因文件尾混入 heredoc 的 EOF 行导致整个模块不可导入，
而调用方的 try/except 兜底把故障静默成 no-op，很久没人发现。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

import sash_memory  # noqa: E402


def test_module_importable_and_compress_works():
    assert callable(sash_memory.compress)
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "U1"},
        {"role": "assistant", "content": "A" * 4000},
        {"role": "user", "content": "U2"},
    ]
    out = sash_memory.compress(msgs)
    assert isinstance(out, list) and out
    assert all(isinstance(m, dict) and "role" in m for m in out)
    # 输入不应被就地修改
    assert msgs[2]["content"] == "A" * 4000
