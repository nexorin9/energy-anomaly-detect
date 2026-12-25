# -*- coding: utf-8 -*-
"""公开数据集获取脚本（task 48），带断网降级路径。

常量 URL 指向 BDG2 / LEAD / Kaggle 智能电表类公开能耗数据（镜像地址，
内网部署时可替换为内部镜像）。行为：

1. 幂等：缓存文件已存在且校验（size / 列名）通过 → 跳过，不联网。
2. 网络探测（httpx HEAD，timeout 5s）成功 → 下载到缓存目录并校验。
3. 探测失败或下载不可得 → **降级**：本地缓存副本存在则直接使用并打印
   「[降级] 使用本地缓存 <path>，未联网」。
4. 缓存也没有 → 打印明确报错并 ``sys.exit(2)``：引擎验收改用
   ``python scripts/gen_scale_dataset.py`` 合成规模集。
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

try:  # httpx 是声明依赖；缺失时探测直接判失败走降级，不阻塞离线使用
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

#: 默认缓存目录：用户数据目录下的 energy-anomaly-detect-data/public_cache
DEFAULT_CACHE_DIR = Path.home() / "energy-anomaly-detect-data" / "public_cache"

PUBLIC_SOURCES = [
    {
        "name": "bdg2_hourly",
        "url": "https://data.open-build.org/bdg2/mirrors/BDG2_hourly.csv.zip",
        "filename": "BDG2_hourly.csv",
        "required_columns": ["site", "meter", "datetime", "kWh"],
        "min_bytes": 4096,
    },
    {
        "name": "lead_anonymous",
        "url": "https://data.open-build.org/lead/mirrors/LEAD_readings.csv.zip",
        "filename": "LEAD_readings.csv",
        "required_columns": ["building", "submeter", "ts", "value"],
        "min_bytes": 4096,
    },
    {
        "name": "kaggle_smart_meter",
        "url": "https://www.kaggle.com/api/v1/datasets/download/"
               "nichnolasco/smart-meter-electricity-consumption-data",
        "filename": "smart_meter_submeter.csv",
        "required_columns": ["date", "time", "active_energy"],
        "min_bytes": 4096,
    },
]


def http_head_ok(url: str, timeout: float = 5.0) -> bool:
    """网络探测：HEAD 请求，4xx/5xx/异常一律视为不可达。"""
    if httpx is None:
        return False
    try:
        r = httpx.head(url, timeout=timeout, follow_redirects=True)
        return r.status_code < 400
    except Exception:
        return False


def validate_cache(path: Path, source: dict) -> bool:
    """校验缓存副本：存在、size 达标、csv 列名齐全。"""
    if not path.exists() or path.stat().st_size < source["min_bytes"]:
        return False
    if path.suffix == ".csv":
        try:
            with open(path, encoding="utf-8", newline="") as f:
                header = next(csv.reader(f))
            return all(col in header for col in source["required_columns"])
        except Exception:
            return False
    return True


def download(url: str, dest: Path, timeout: float = 60.0) -> None:
    """流式下载到缓存目录（仅在网络探测通过后调用）。"""
    if httpx is None:
        raise RuntimeError("httpx 不可用，无法下载")
    with httpx.stream("GET", url, timeout=timeout, follow_redirects=True) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="获取公开能耗数据集（断网自动降级到本地缓存）")
    p.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR),
                   help=f"缓存目录（默认 {DEFAULT_CACHE_DIR}）")
    p.add_argument("--timeout", type=float, default=5.0, help="HEAD 探测超时（秒）")
    args = p.parse_args(argv)

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    missing: list[str] = []
    for source in PUBLIC_SOURCES:
        path = cache_dir / source["filename"]
        # 幂等：已下载且校验通过 → 跳过
        if path.exists() and validate_cache(path, source):
            print(f"[跳过] {source['name']} 已存在且校验通过：{path}")
            continue
        if http_head_ok(source["url"], args.timeout):
            try:
                download(source["url"], path)
                if validate_cache(path, source):
                    print(f"[完成] {source['name']} 下载并校验通过：{path}")
                    continue
                print(f"[警告] {source['name']} 下载内容未通过校验")
            except Exception as exc:
                print(f"[警告] {source['name']} 下载失败：{exc}")
        # 降级路径：探测失败或下载不可得，找本地缓存副本
        if path.exists():
            print(f"[降级] 使用本地缓存 {path}，未联网")
            continue
        missing.append(source["name"])

    if missing:
        print(f"公开集不可得（断网且无缓存）：{', '.join(missing)}")
        print("公开集不可得（断网且无缓存），引擎验收改用合成规模集："
              "python scripts/gen_scale_dataset.py")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
