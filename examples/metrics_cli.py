"""公开模拟数据 CLI：只读取指定 CSV，并把结果输出为 JSON。"""

import csv
import json
import math
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) != 2:
        raise ValueError("需要一个 CSV 文件路径")
    path = Path(sys.argv[1])
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("CSV 文件超过 1 MiB")
    with path.open(encoding="utf-8", newline="") as stream:
        rows = []
        for row in csv.DictReader(stream):
            value = float(row["value"])
            if not math.isfinite(value):
                raise ValueError("指标值必须是有限数值")
            rows.append({"name": row["name"], "value": value})
            if len(rows) > 10000:
                raise ValueError("CSV 行数超过上限")
    print(json.dumps({"rows": rows}, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        print(f"指标读取失败：{type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
