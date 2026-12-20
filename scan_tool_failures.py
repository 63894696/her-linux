#!/usr/bin/env python3
"""扫描 her 事件日志，汇总工具调用失败情况。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import voice_orchestrator as vo

if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else ""
    print(vo.scan_tool_failures(path))