"""实时指数核心清单 — 产品级固定契约 (单一权威)。

指数展示层 (侧栏指数条 / 市场总览) 固定四只核心指数, 不开放配置:
- 数据源边界: TickFlow 与 fuyao 指数快照双源均完整覆盖, 无降级分歧;
- 后端消费方 (quote_service / overview / sector_monitor) 与前端 Layout
  统一引用此处, 不得各自维护副本。

监控规则的指数标的不受此限 — quote_service 会把启用规则的指数并入显式拉取。
"""

CORE_INDEX_NAMES: dict[str, str] = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "000680.SH": "科创综指",
}

CORE_INDEX_SYMBOLS: tuple[str, ...] = tuple(CORE_INDEX_NAMES.keys())

# 大盘研究页消费的全部指数 — 17:00 日K刷新任务与手动刷新按钮的拉取清单。
# 组成 = 核心四只 ∪ 温度计九大宽基 (app/custom/market/thermometer.py CORE_INDEXES,
# 新增宽基须两处同步) ∪ 风格罗盘补充 (券商/银行; 中证2000/沪深300 已含于宽基)。
# 温度计/罗盘只读本地分区, 此前 17:00 任务只拉核心四只导致研究页指数停留在
# 一次性深回填时点 — 清单在此汇聚, 保证研究页数据每日跟进。
RESEARCH_INDEX_NAMES: dict[str, str] = {
    **CORE_INDEX_NAMES,
    "000300.SH": "沪深300",
    "000905.SH": "中证500",
    "000852.SH": "中证1000",
    "932000.SH": "中证2000",
    "000688.SH": "科创50",
    "899050.BJ": "北证50",
    "399975.SZ": "证券公司",
    "399986.SZ": "中证银行",
}
RESEARCH_INDEX_SYMBOLS: tuple[str, ...] = tuple(RESEARCH_INDEX_NAMES.keys())
