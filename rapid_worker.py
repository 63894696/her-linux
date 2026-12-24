"""RapidOCR 快路径 worker（由系统 Python 运行；agents venv 未安装 rapidocr）。"""
import json
import sys
import time

from rapidocr_onnxruntime import RapidOCR


def main() -> int:
    image, out_path = sys.argv[1], sys.argv[2]
    t0 = time.time()
    engine = RapidOCR()
    load_s = round(time.time() - t0, 2)
    t1 = time.time()
    result, _ = engine(image)
    infer_s = round(time.time() - t1, 2)
    lines = [item[1] for item in (result or [])]
    text = "\n".join(lines)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(json.dumps({"engine": "rapidocr", "load_s": load_s, "infer_s": infer_s,
                      "lines": len(lines), "chars": len(text)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
