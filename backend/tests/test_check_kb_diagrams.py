"""scripts/check_kb_diagrams.py 知识库图形质量检查器的单元测试。

其中 test_real_kb_diagrams_all_clean 是知识库图形质量的回归守卫:
任何往 knowledge_books/*.md 新增/修改图形 (ASCII 对齐缺陷、SVG 越界/重叠/
不良构) 的改动都必须先通过该检查器, 防止"东倒西歪/重叠"图形再次混入。
"""
from pathlib import Path

from app.services import knowledge_store as _ks
from app.services import knowledge_svgs as _ksv
from scripts.check_kb_diagrams import (
    check_ascii_block,
    check_svg_blocks,
    cols_of,
    disp_width,
    extract_blocks,
)

BOOKS_DIR = Path(__file__).resolve().parent.parent / "app" / "services" / "knowledge_books"


# ---------------- 宽度模型 ----------------

def test_disp_width_cjk_vs_latin():
    assert disp_width("ab") == 2
    assert disp_width("始计") == 4
    assert disp_width("a始") == 3


def test_cols_of_reports_display_columns():
    assert cols_of("│ 始计 │", {"│"}) == [1, 8]


# ---------------- ASCII 块检查 ----------------

def test_plain_text_block_passes():
    assert check_ascii_block(["1条原文金句 → 用自己的话复述"], 0) == []


def test_indented_tree_block_is_skipped():
    """缩进树 (├──/└──) 每行独立渲染, 不做框线对齐检查。"""
    tree = [
        "第一步·庙算（始计篇）",
        "├── 五事评估",
        "│   ├── 道（逻辑）：买入逻辑是什么？",
        "│   └── 法（纪律）：我的纪律能否执行？",
        "└── 决策：做不做？",
    ]
    assert check_ascii_block(tree, 0) == []


def test_tree_rule_does_not_swallow_box_diagrams():
    """方框底边 (└─────┘) 的 └── 后是连续 ─, 不得被当成缩进树跳过。"""
    bad_box = [
        "┌──────────────┐",
        "│ 五事七计庙算 │",  # 对齐: │@1,16
        "│ ① 始计篇    │",  # 错位: 内容窄 1 列, │@1,15
        "└──────────────┘",
    ]
    issues = check_ascii_block(bad_box, 0)
    assert any("边框列错位" in m for m in issues)


def test_border_width_mismatch_reported():
    bad = [
        "┌──────────┐",
        "└──────────┘",
        "┌──────────────┐",
        "└──────────────┘",
    ]
    issues = check_ascii_block(bad, 0)
    assert any("边框行显示宽度不一致" in m for m in issues)


def test_connector_misalignment_reported():
    bad = [
        "┌──────┐",
        "│ abc  │",
        "└──────┘",
        "│      ▼",  # ▼@列8, 上一行 └──────┘ 无任何连接点 (│/┬/┴/▼/↓)
    ]
    issues = check_ascii_block(bad, 0)
    assert any("不对齐" in m for m in issues)


def test_well_aligned_box_passes():
    good = [
        "┌────────────┐",
        "│ 五事七计庙算 │",
        "└──────┬─────┘",
        "       ▼",
    ]
    assert check_ascii_block(good, 0) == []


# ---------------- SVG 块检查 ----------------

def _svg(body: str, viewBox: str = "0 0 200 100") -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewBox}">{body}</svg>'


def test_good_svg_passes():
    svg = _svg('<text x="100" y="50" font-size="10" text-anchor="middle">始计篇</text>')
    assert check_svg_blocks(svg) == []


def test_svg_missing_view_box_reported():
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><text x="1" y="1">a</text></svg>'
    issues = check_svg_blocks(svg)
    assert any("缺少 viewBox" in m for m in issues)


def test_svg_invalid_view_box_reported():
    svg = _svg('<text x="1" y="1">a</text>', viewBox="0 0 0 100")
    issues = check_svg_blocks(svg)
    assert any("viewBox 非法" in m for m in issues)


def test_svg_malformed_xml_reported():
    svg = "<svg><text>abc</svg>"
    issues = check_svg_blocks(svg)
    assert any("XML 不良构" in m for m in issues)


def test_svg_text_overflow_reported():
    svg = _svg('<text x="190" y="50" font-size="10">很长的文本会越界</text>')
    issues = check_svg_blocks(svg)
    assert any("文本越界" in m for m in issues)


def test_svg_text_overlap_reported():
    body = (
        '<text x="50" y="50" font-size="10">始计篇</text>'
        '<text x="58" y="52" font-size="10">作战篇</text>'
    )
    issues = check_svg_blocks(_svg(body))
    assert any("文本重叠" in m for m in issues)


def test_svg_all_empty_text_reported():
    svg = _svg('<text x="1" y="1" font-size="10"> </text>')
    issues = check_svg_blocks(svg)
    assert any("所有 <text> 为空" in m for m in issues)


# ---------------- 提取 ----------------

def test_extract_blocks():
    md = "前文\n```\n图1\n```\n后文\n```\n模板2\n```\n"
    blocks = extract_blocks(md)
    assert [b[1] for b in blocks] == [["图1"], ["模板2"]]
    assert blocks[0][0] == 2  # 0-based 起始行


# ---------------- 真实知识库守卫 ----------------

def test_real_kb_diagrams_all_clean():
    """全量守卫: 修复后所有 md 的 ASCII 块 0 缺陷、SVG 0 问题, 且 9 个重制 SVG 在位。"""
    files = sorted(BOOKS_DIR.glob("*.md"))
    assert len(files) >= 7, f"knowledge_books 目录异常: {BOOKS_DIR}"
    total_svgs = 0
    for f in files:
        text = f.read_text(encoding="utf-8")
        svg_issues = check_svg_blocks(text)
        assert svg_issues == [], f"{f.name}: {svg_issues}"
        total_svgs += text.count("<svg")
        for start, blk in extract_blocks(text):
            issues = check_ascii_block(blk, start)
            assert issues == [], f"{f.name} L{start + 1}: {issues}"
    assert total_svgs >= 9, "重制的 9 个 SVG 不在位"


# ---------------- 生成 SVG (knowledge_svgs) 守卫 ----------------


def test_generated_svg_functions_all_clean():
    """全量守卫: knowledge_store 暴露的全部 svg_* 生成函数 0 问题 (越界/重叠/不良构)。"""
    names = sorted(n for n in dir(_ks) if n.startswith("svg_"))
    assert len(names) >= 75, f"生成 SVG 数量异常: {len(names)}"
    for n in names:
        issues = check_svg_blocks(getattr(_ks, n)())
        assert issues == [], f"{n}: {issues}"


def test_generated_svgs_trader_semantics():
    """交易者语义锚点: 防止修复后的方向/转义/关键价位语义回退。"""
    # A股颜色约定: 红涨绿跌
    assert _ksv.BULL == "#C74040", "阳线/看涨必须保持红色"
    assert _ksv.BEAR == "#2D9B65", "阴线/看跌必须保持绿色"
    # 金叉/死叉方向语义: MACD/KDJ/MA 必须同时具备金叉与死叉标注 (方向正确)
    assert "金叉 (DIF上穿DEA)" in _ks.svg_macd()
    assert "死叉 (DIF下穿DEA)" in _ks.svg_macd()
    assert "金叉 (K上穿D)" in _ks.svg_kdj()
    assert "死叉 (K下穿D)" in _ks.svg_kdj()
    assert "金叉 (MA5上穿MA10)" in _ks.svg_ma_lines()
    assert "死叉 (MA5下穿MA10)" in _ks.svg_ma_lines()
    # XML 转义: 含 < 的文案必须以 &lt; 落盘 (裸 < 会导致 SVG 不良构)
    assert "阴2收盘 &lt; 阴1收盘" in _ks.svg_kong_fang_pao()
    assert "收缩区 (&lt;50)" in _ks.svg_pmi()
    assert "通缩 (CPI &lt; 0)" in _ks.svg_cpi_ppi()
    assert "弱势区 (&lt;100)" in _ks.svg_dxy()
    assert "低波动 &lt;15 (自满)" in _ks.svg_vix()
    assert "超卖区 (&lt;20)" in _ks.svg_rsi()
    assert "低换手 (&lt;1%)" in _ks.svg_turnover_rate()
    # v12 图文语义一致性锚点: 图形标注不得与正文表格矛盾
    assert "活跃 (3-7%)" in _ks.svg_turnover_rate(), "换手率图 3-7% 须标'活跃' (正文: 1-3% 正常, 3-7% 活跃)"
    assert "正常 (3-7%)" not in _ks.svg_turnover_rate()
    assert "长下影线" not in _ks.svg_long_shadow(), "kb_0035 长上影线条目不得混入下影线内容"
    assert "下方支撑强" in _ks.svg_long_shadow_lower(), "kb_0036 长下影线须有配图"
    assert "686万 (2020.3, 示意)" in _ks.svg_initial_claims(), "初请峰值须与正文 686万 一致"
    assert "680K" not in _ks.svg_initial_claims(), "旧 10 倍量级错误标注不得回退"
    assert "20 波动加大" in _ks.svg_vix(), "VIX 20 门槛须与正文 20-30 不安/波动加大 一致"
    assert "正常偏高" not in _ks.svg_vix()
    # 人民币汇率关键点位标注 (y=180→6.20 人民币最强, y=70→7.30 贬值最深)
    rmb = _ks.svg_rmb_exchange()
    assert "6.20" in rmb and "7.30" in rmb
    # seed 级: kb_0036 长下影线条目必须配图 (v12 拆图后)
    seed36 = next(e for e in _ks._build_seed() if e["title"] == "长下影线")
    assert "<svg" in seed36["content"] and "下方支撑强" in seed36["content"]


def test_generated_svgs_realism_anchors():
    """v13 交易者真实感锚点: 标注必须落在真实K线/真实计算值上, 防回退。"""
    import re

    # 突破战法: 突破圆点必须挂在第9根放量阳线上 (x=350, 收盘10.8首次站上压力10.5)
    assert 'cx="350"' in _ks.svg_breakthrough(), "突破点不得标在未破位的K线上"
    # 套牢盘: 买入圆点必须挂在收盘10.8的那根K线上 (x=80), 与文案'买入 10.8'一致
    assert 'cx="80"' in _ks.svg_locked_in()
    # 孕线: 反转形态必须带趋势上下文, 不得凭空两根K线
    harami = _ks.svg_harami()
    assert "下跌趋势" in harami and "上涨趋势" in harami
    # MA: 金叉/死叉圆点必须落在运行时计算的交叉价上 (10.09 / 10.20)
    ma = _ks.svg_ma_lines()
    assert 'cx="265" cy="79"' in ma, "金叉点须按真实 MA 交叉价定位"
    assert 'cx="440" cy="76"' in ma, "死叉点须按真实 MA 交叉价定位"
    # 除权图: 缺口矩形高度须与新几何一致 (sc=32: 20元线y=50 → 18元线y=114)
    assert 'height="64"' in _ks.svg_ex_dividend()
    # 缺口图: 四类缺口矩形必须清晰可辨 (重设计后缺口高度 >= 3px, 旧版仅 0.4-2px)
    gaps = [float(v) for v in re.findall(r'height="([\d.]+)" fill="#\w+" opacity="0.2"', _ks.svg_gap_types())]
    assert len(gaps) == 4 and min(gaps) >= 3, f"缺口矩形过小不可辨: {gaps}"
    # MACD 底背离: 价格创新低 (第二低点屏幕 y 更大) 且 DIF 谷值抬高 (第二谷屏幕 y 更小)
    md = _ks.svg_macd_divergence()
    assert "30,208" not in md, "旧手绘 DIF 折线不得回退, DIF 必须由价格运行时计算"
    price_lows = re.findall(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="3" fill="#2D9B65"', md)
    assert len(price_lows) == 2
    (px1, py1), (px2, py2) = ((float(a), float(b)) for a, b in price_lows)
    assert px1 < px2 and py2 > py1, "价格第二低点必须更低 (创新低)"
    dif_troughs = re.findall(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="3" fill="#F59E0B"', md)
    assert len(dif_troughs) == 2
    (dx1, dy1), (dx2, dy2) = ((float(a), float(b)) for a, b in dif_troughs)
    assert dx1 < dx2 and dy2 < dy1, "DIF 第二谷值必须抬高 (底背离成立)"
    # MACD 指标图: 柱高必须由 DIF-DEA 真实计算 (span 随序列动态映射, 无固定字面量)
    assert "金叉 (DIF上穿DEA)" in _ks.svg_macd() and "死叉 (DIF下穿DEA)" in _ks.svg_macd()
