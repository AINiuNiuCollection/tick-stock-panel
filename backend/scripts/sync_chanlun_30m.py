"""chanlun-pro 股票 30 分钟K → 本工程自有分区同步脚本 (手动 CLI 入口)。

同步核心在 app/custom/czsc/adapters/kline/sync_30m.py (与 daily_pipeline
交易日 16:55 自动调度任务共用); 本脚本仅是命令行薄壳, 手动补数/初次接入用。

背景 (docs/chanlun_csv_source_design_2026-12-02.md):
    运行时源 Local30mKlineSource 只读本工程自有分区 data/kline_30m/，
    对 chanlun-pro 零依赖; 按 (symbol, dt) 合并, 上游缩水绝不删除已同步数据。
    股票 30m 的 vol 已是股、amount 已是元, 原样透传零换算。

用法:
    cd backend && ./.venv/Scripts/python.exe scripts/sync_chanlun_30m.py
    (配置 CHANLUN_KLINES_DIR 后, 后端调度器每个交易日 16:55 也会自动执行)

环境变量:
    CHANLUN_KLINES_DIR  chanlun-pro K线缓存目录 (默认 ~/.chanlun_pro/klines/a);
                        为空或目录不存在时打印提示并以 0 退出 (静默跳过)。

验证:
    同步后运行 /czsc 分析 30分钟, 响应 source 应为 local_30m 且毫秒级返回。

排错:
    日志含 "skip non-stock file" 的为非股票代码 (指数/ETF/北交所) — 属预期过滤;
    分区写入失败检查 data 目录磁盘权限; 幂等可重复执行。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.custom.czsc.adapters.kline.sync_30m import run_scheduled_sync


def main() -> int:
    stats = run_scheduled_sync()
    if stats.get("status") != "ok":
        print(f"30m sync skipped: {stats.get('reason')}")
        return 0
    print(
        f"synced {stats['symbols']} symbols, {stats['partitions']} partitions "
        f"({stats['changed']} changed), {stats['rows']} rows total in {stats['root']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
