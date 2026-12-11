"""知识库图形质量检查器。

对 knowledge_books/*.md 中的围栏代码块做程序化检查:
1. ASCII 图形对齐: 以 "CJK(W/F)=2列、其余=1列" 的显示宽度模型, 检查
   方框边框 (│/┌/└) 列一致性、同行宽度一致性、连接符 (│/▼/↓/┬/┴) 列对齐。
   缩进树 (├──/└──/└→) 每行独立渲染、无跨行列对齐要求, 跳过框线检查。
2. SVG 图形规范: 提取 <svg>...</svg> 块, 校验 XML 良构、含 viewBox、
   尺寸为正、文本节点非空、文本不越出 viewBox、文本两两不重叠。

输出: 每文件每块的缺陷清单; 退出码 0=全部合格, 1=存在缺陷。

用法: python scripts/check_kb_diagrams.py [--dir <knowledge_books目录>]
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

BOX_CHARS = set("─│┌┐└┘├┤┬┴┼╭╮╰╯")
VCONN_CHARS = set("│▼↓↑┬┴├┤")
# 缩进树特征: ├── / └── 后跟空白 (树标签), 或 └→ / ├→ 连接符。
# 方框底边 (└─────┘) 的 └── 后是连续 ─, 不匹配。
_TREE_RE = re.compile(r"(?:├──|└──)\s|└→|├→")


def disp_width(s: str) -> int:
    """显示宽度: East Asian W/F 记 2 列, 其余 1 列 (wcwidth 通用约定)。"""
    w = 0
    for ch in s:
        ea = unicodedata.east_asian_width(ch)
        w += 2 if ea in ("W", "F") else 1
    return w


def cols_of(s: str, targets: set[str]) -> list[int]:
    """返回 target 字符所在的显示列 (1-based)。"""
    cols: list[int] = []
    col = 1
    for ch in s:
        if ch in targets:
            cols.append(col)
        col += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return cols


def check_ascii_block(lines: list[str], start_line: int) -> list[str]:
    """检查一个 ASCII 图形块, 返回缺陷描述列表 (空=合格)。"""
    issues: list[str] = []
    # 缩进树 (├──/└──/└→): 每行独立渲染, 无跨行列对齐要求
    if any(_TREE_RE.search(ln) for ln in lines):
        return issues
    # 只检查含制表框线的行组
    box_rows = [
        (i, ln)
        for i, ln in enumerate(lines)
        if any(c in BOX_CHARS for c in ln)
    ]
    if not box_rows:
        return issues  # 纯文本块, 不做图形检查

    # 连续行组 (允许组间空行间隔 ≤1)
    groups: list[list[tuple[int, str]]] = []
    for item in box_rows:
        if groups and item[0] - groups[-1][-1][0] <= 2:
            groups[-1].append(item)
        else:
            groups.append([item])

    for g in groups:
        # 1) 组内行宽一致性: 边框行 (含 ─ 横线) 宽度必须两两相等
        border_rows = [(i, ln) for i, ln in g if "─" in ln]
        if border_rows:
            widths = {disp_width(ln.rstrip()) for _, ln in border_rows}
            if len(widths) > 1:
                detail = ", ".join(f"L{start_line+i+1}={w}" for i, ln in border_rows for w in [disp_width(ln.rstrip())])
                issues.append(f"边框行显示宽度不一致 ({detail})")
        # 2) 左右边框列一致性: │ 出现列在各行应一致 (框体行)
        pipe_rows = [(i, ln) for i, ln in g if "│" in ln]
        if pipe_rows:
            col_sets = [(start_line + i + 1, cols_of(ln, {"│"})) for i, ln in pipe_rows]
            main_cols: list[int] = []
            for _, cols in col_sets:
                if len(cols) >= 2:
                    main_cols = cols
                    break
            if main_cols:
                for ln_no, cols in col_sets:
                    if len(cols) >= 2:
                        # 框体内容行: 首列与末列须与主列吻合
                        if cols[0] != main_cols[0] or cols[-1] != main_cols[-1]:
                            issues.append(
                                f"L{ln_no} 边框列错位 (│@{cols} 期望首末 [{main_cols[0]},{main_cols[-1]}])"
                            )
                    elif cols[0] not in main_cols:
                        issues.append(f"L{ln_no} 连接符列 {cols[0]} 不在边框列 {main_cols} 上")
        # 3) 连接符 ▼/↓ 与其上方 ┬/│/边框中点对齐
        for idx in range(1, len(g)):
            i_prev, ln_prev = g[idx - 1]
            i_cur, ln_cur = g[idx]
            for ch in ("▼", "↓"):
                cur_cols = cols_of(ln_cur, {ch})
                if not cur_cols:
                    continue
                prev_cols = cols_of(ln_prev, {"│", "┬", "┴", "▼", "↓"})
                for c in cur_cols:
                    if not prev_cols or min(abs(c - p) for p in prev_cols) > 0:
                        issues.append(
                            f"L{start_line+i_cur+1} '{ch}'@列{c} 与上一行连接点列 {prev_cols} 不对齐"
                        )
    return issues


def _text_width(text: str, size: float) -> float:
    """估算文本像素宽: East Asian W/F/A 记 1.0×size, 其余 0.62×size。"""
    w = 0.0
    for ch in text:
        ea = unicodedata.east_asian_width(ch)
        w += size * (1.0 if ea in ("W", "F", "A") else 0.62)
    return w


def _text_boxes(root: ET.Element) -> list[tuple[float, float, float, float, str]]:
    """收集 <text> 的估算 bbox: (x0, y0, x1, y1, 内容)。y 为基线。"""
    boxes: list[tuple[float, float, float, float, str]] = []
    for t in root.iter():
        if not (t.tag == "text" or t.tag.endswith("}text")):
            continue
        content = (t.text or "").strip()
        if not content:
            continue
        try:
            x = float(t.attrib.get("x", 0))
            y = float(t.attrib.get("y", 0))
            size = float(t.attrib.get("font-size", 16))
        except ValueError:
            continue
        anchor = t.attrib.get("text-anchor", "start")
        w = _text_width(content, size)
        if anchor == "middle":
            x0, x1 = x - w / 2, x + w / 2
        elif anchor == "end":
            x0, x1 = x - w, x
        else:
            x0, x1 = x, x + w
        y0, y1 = y - size * 0.85, y + size * 0.25  # 基线上探/下探
        boxes.append((x0, y0, x1, y1, content))
    return boxes


def _check_svg_layout(root: ET.Element, w: float, h: float, label: str) -> list[str]:
    """文本越界与文本-文本重叠检测。"""
    issues: list[str] = []
    boxes = _text_boxes(root)
    for x0, y0, x1, y1, content in boxes:
        if x0 < -0.5 or y0 < -0.5 or x1 > w + 0.5 or y1 > h + 0.5:
            issues.append(
                f"{label}: 文本越界 ({content!r} bbox=({x0:.0f},{y0:.0f})-({x1:.0f},{y1:.0f})"
                f" 超出 viewBox {w:.0f}x{h:.0f})"
            )
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            ax0, ay0, ax1, ay1, ac = boxes[i]
            bx0, by0, bx1, by1, bc = boxes[j]
            ox = min(ax1, bx1) - max(ax0, bx0)
            oy = min(ay1, by1) - max(ay0, by0)
            if ox > 1.0 and oy > 1.0:
                issues.append(f"{label}: 文本重叠 ({ac!r} 与 {bc!r}, 交叠 {ox:.0f}x{oy:.0f}px)")
    return issues


def check_svg_blocks(text: str) -> list[str]:
    """提取并校验 <svg> 块。"""
    issues: list[str] = []
    idx = text.find("<svg")
    n = 0
    while idx != -1:
        n += 1
        end = text.find("</svg>", idx)
        if end == -1:
            issues.append(f"SVG#{n}: 缺少 </svg> 闭合")
            break
        svg = text[idx:end + 6]
        try:
            root = ET.fromstring(svg)
        except ET.ParseError as e:
            issues.append(f"SVG#{n}: XML 不良构 ({e})")
            idx = text.find("<svg", end)
            continue
        if "viewBox" not in root.attrib:
            issues.append(f"SVG#{n}: 缺少 viewBox")
        else:
            parts = root.attrib["viewBox"].replace(",", " ").split()
            try:
                _vx, _vy, vw, vh = (float(p) for p in parts)
            except ValueError:
                vw = vh = 0.0
            if len(parts) != 4 or vw <= 0 or vh <= 0:
                issues.append(f"SVG#{n}: viewBox 非法 ({root.attrib['viewBox']})")
            else:
                issues += _check_svg_layout(root, vw, vh, f"SVG#{n}")
        if root.text and root.text.strip():
            pass  # 文本在子节点, 正常
        # 文本节点内容检查
        texts = [t.text or "" for t in root.iter() if t.tag.endswith("}text") or t.tag == "text"]
        empty_labels = sum(1 for t in texts if not t.strip())
        if texts and empty_labels == len(texts):
            issues.append(f"SVG#{n}: 所有 <text> 为空")
        idx = text.find("<svg", end)
    return issues


def extract_blocks(md: str) -> list[tuple[int, list[str]]]:
    """提取围栏代码块: [(起始行号0based, [行...]), ...]"""
    lines = md.split("\n")
    blocks: list[tuple[int, list[str]]] = []
    i = 0
    while i < len(lines):
        if lines[i].strip().startswith("```"):
            start = i + 1
            j = start
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            blocks.append((start, lines[start:j]))
            i = j + 1
        else:
            i += 1
    return blocks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", default=str(Path(__file__).parent.parent / "app" / "services" / "knowledge_books"))
    args = parser.parse_args()

    root = Path(args.dir)
    files = sorted(root.glob("*.md"))
    if not files:
        print(f"no md files under {root}")
        return 1

    total_blocks = 0
    bad_blocks = 0
    all_svg_issues: list[str] = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        svg_issues = check_svg_blocks(text)
        all_svg_issues += [f"{f.name}: {msg}" for msg in svg_issues]
        blocks = extract_blocks(text)
        file_bad = 0
        for start, blk in blocks:
            if not blk:
                continue
            total_blocks += 1
            issues = check_ascii_block(blk, start)
            if issues:
                bad_blocks += 1
                file_bad += 1
                print(f"\n[缺陷] {f.name} L{start+1}-L{start+len(blk)}")
                for msg in issues:
                    print(f"  - {msg}")
        print(f"{f.name}: {len(blocks)} 块, 缺陷 {file_bad} 块")

    print(f"\n==== 汇总: {len(files)} 文件, {total_blocks} 图形块, 缺陷 {bad_blocks} 块, SVG 问题 {len(all_svg_issues)} 处 ====")
    for msg in all_svg_issues:
        print(f"  - {msg}")
    return 0 if (bad_blocks == 0 and not all_svg_issues) else 1


if __name__ == "__main__":
    sys.exit(main())
