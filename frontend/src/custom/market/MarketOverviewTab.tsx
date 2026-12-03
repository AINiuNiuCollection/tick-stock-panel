/**
 * Tab 0 总览仪表盘 (设计 §1.1, v3-④ 图表化重构; v4 加温度计+情绪) — "现在是什么市, 处于什么位置?"
 *
 * 铁律: 零预测性文字 — 只呈现状态与统计事实, 判断留给交易员。
 * v4 新增首屏: ①情绪摘要条 (连板梯队/涨跌家数, regime 未回算时降级提示)
 *             ②跨指数温度计热力表 (9 宽基 × 涨跌幅/均线偏离/波动/量能)
 * 图表: 近250日价格走势 (K线+MA20/60+事件旗标) / 量能水位 / MA20 偏离。
 * 文字压缩为底部小卡: 当前状态 / 缠论快照 / 临近事件。
 */
import { useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, CalendarDays, ClipboardList, Compass, Crosshair, Gauge, Loader2, RefreshCw, Thermometer, TrendingDown, TrendingUp } from 'lucide-react'
import {
  api,
  type MarketLevels,
  type MarketOverviewResponse,
  type MarketSentimentResponse,
  type MarketStyleCompassPair,
  type MarketStyleCompassResponse,
  type MarketThermometerRow,
} from '@/lib/api'
import { useTheme } from '@/lib/theme'

const UP_COLOR = '#e24b4a'
const DN_COLOR = '#1d9e75'
const MA20_COLOR = '#f59e0b'
const MA60_COLOR = '#8b5cf6'
const FLAG_POS = '#c0392b'
const FLAG_NEG = '#1d9e75'

function fmtNum(v: number | null | undefined, digits = 2): string {
  return v == null ? '—' : v.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function fmtPct(v: number | null | undefined): string {
  return v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

function fmtAmount(v: number | null | undefined): string {
  if (v == null) return '—'
  if (v >= 1e12) return `${(v / 1e12).toFixed(2)} 万亿`
  if (v >= 1e8) return `${(v / 1e8).toFixed(0)} 亿`
  return v.toLocaleString('zh-CN')
}

const VOLUME_LEVEL_LABEL: Record<string, string> = {
  extreme_high: '极端放量',
  extreme_low: '极端缩量',
  normal: '常态区间',
}

/** 核心宽基清单 (总览图表选择器 + 温度计 + 历史规律共用, 单一来源) */
export const CORE_INDEX_OPTIONS: { symbol: string; name: string }[] = [
  { symbol: '000001.SH', name: '上证指数' },
  { symbol: '399001.SZ', name: '深证成指' },
  { symbol: '000300.SH', name: '沪深300' },
  { symbol: '000905.SH', name: '中证500' },
  { symbol: '000852.SH', name: '中证1000' },
  { symbol: '932000.SH', name: '中证2000' },
  { symbol: '399006.SZ', name: '创业板指' },
  { symbol: '000688.SH', name: '科创50' },
  { symbol: '899050.BJ', name: '北证50' },
]

/** 通用 echarts 容器: init 一次 + ResizeObserver 兜底 resize */
function useChart(option: echarts.EChartsCoreOption, deps: unknown[], height: number | string) {
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  useEffect(() => {
    if (!ref.current) return
    if (!chartRef.current) chartRef.current = echarts.init(ref.current)
    const chart = chartRef.current
    chart.setOption(option, { notMerge: true })
  }, deps) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !ref.current) return
    const onResize = () => chart.resize()
    let ro: ResizeObserver | undefined
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(onResize)
      ro.observe(ref.current)
    }
    return () => {
      ro?.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])
  return <div ref={ref} style={{ height, width: '100%' }} />
}

/** 全历史视图初始只显示最近 250 根, 避免 30+ 年 K 线挤成一团; 年份/近250日视图不缩放。 */
function defaultZoom(dates: string[]): { start: number; end: number } {
  return { start: dates.length > 250 ? (1 - 250 / dates.length) * 100 : 0, end: 100 }
}

function PriceChart({ data, height = 360 }: { data: MarketOverviewResponse; height?: number }) {
  const theme = useTheme()
  const c = data.chart
  const closes = c.ohlc.map((r) => r[1])
  const flags = c.event_flags
    .map((f) => {
      const idx = c.dates.indexOf(f.date)
      if (idx < 0) return null
      const bar = c.ohlc[idx]
      const color = f.category === 'trade' ? FLAG_POS : FLAG_NEG
      return {
        coord: [idx, bar[2] * 0.99],
        symbol: 'triangle',
        symbolSize: 10,
        itemStyle: { color },
        label: { show: true, formatter: '▌', fontSize: 10, color, position: 'bottom' },
        eventTitle: `${f.date} ${f.title}`,
      }
    })
    .filter((p): p is NonNullable<typeof p> => p !== null)
  const last = c.dates.length - 1
  const lastClose = closes[last]
  const option: echarts.EChartsCoreOption = {
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
    legend: { top: 0, data: ['收盘', 'MA20', 'MA60'], textStyle: { color: theme === 'dark' ? '#fff' : '#27272A' } },
    grid: { left: 8, right: 16, top: 26, bottom: 24, containLabel: true },
    xAxis: {
      type: 'category',
      data: c.dates,
      axisLabel: { formatter: (v: string) => v.slice(0, 7) },
    },
    yAxis: { type: 'value', scale: true, splitLine: { lineStyle: { color: '#eef0f3' } } },
    dataZoom: [{ type: 'inside', ...defaultZoom(c.dates) }],
    series: [
      {
        name: '收盘',
        type: 'candlestick',
        data: c.ohlc,
        itemStyle: { color: UP_COLOR, color0: DN_COLOR, borderColor: UP_COLOR, borderColor0: DN_COLOR },
        markPoint: {
          data: [
            ...flags,
            {
              coord: [last, lastClose],
              symbol: 'pin',
              symbolSize: 46,
              itemStyle: { color: UP_COLOR },
              label: { show: true, formatter: lastClose.toFixed(0), fontSize: 10, color: '#fff' },
            },
          ] as any[],
          animation: false,
        },
      },
      { name: 'MA20', type: 'line', data: c.ma20, showSymbol: false, lineStyle: { width: 1.2, color: MA20_COLOR }, itemStyle: { color: MA20_COLOR } },
      { name: 'MA60', type: 'line', data: c.ma60, showSymbol: false, lineStyle: { width: 1.2, color: MA60_COLOR }, itemStyle: { color: MA60_COLOR } },
    ],
  }
  return useChart(option, [data, theme], height)
}

function VolumeChart({ data, height = 180 }: { data: MarketOverviewResponse; height?: number }) {
  const theme = useTheme()
  const c = data.chart
  const option: echarts.EChartsCoreOption = {
    tooltip: { trigger: 'axis' },
    legend: { top: 0, data: ['日成交额', '5日均额'], textStyle: { color: theme === 'dark' ? '#fff' : '#27272A' } },
    grid: { left: 8, right: 16, top: 26, bottom: 24, containLabel: true },
    xAxis: { type: 'category', data: c.dates, axisLabel: { show: false } },
    yAxis: {
      type: 'value',
      axisLabel: { formatter: (v: number) => (v >= 1e8 ? `${(v / 1e8).toFixed(0)}亿` : `${v}`) },
      splitLine: { lineStyle: { color: '#eef0f3' } },
    },
    dataZoom: [{ type: 'inside', ...defaultZoom(c.dates) }],
    series: [
      { name: '日成交额', type: 'bar', data: c.amounts, itemStyle: { color: '#93c5fd' } },
      { name: '5日均额', type: 'line', data: c.amt5, showSymbol: false, lineStyle: { width: 1.4, color: MA20_COLOR }, itemStyle: { color: MA20_COLOR } },
    ],
  }
  return useChart(option, [data, theme], height)
}

function DevChart({ data, height = 180 }: { data: MarketOverviewResponse; height?: number }) {
  const c = data.chart
  // MA20 偏离% = (close-MA20)/MA20*100, 前端逐点计算 (与后端 price.ma20_dev_pct 同口径)
  const dev = c.ohlc.map((r, i) => {
    const ma = c.ma20[i]
    return ma == null || ma === 0 ? null : ((r[1] - ma) / ma) * 100
  })
  const option: echarts.EChartsCoreOption = {
    tooltip: {
      trigger: 'axis',
      valueFormatter: (v: number) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`),
    },
    grid: { left: 8, right: 16, top: 14, bottom: 24, containLabel: true },
    xAxis: { type: 'category', data: c.dates, axisLabel: { show: false } },
    yAxis: {
      type: 'value',
      axisLabel: { formatter: (v: number) => `${v}%` },
      splitLine: { lineStyle: { color: '#eef0f3' } },
    },
    dataZoom: [{ type: 'inside', ...defaultZoom(c.dates) }],
    series: [
      {
        name: 'MA20偏离',
        type: 'line',
        data: dev,
        showSymbol: false,
        lineStyle: { width: 1.4, color: MA60_COLOR },
        itemStyle: { color: MA60_COLOR },
        areaStyle: { opacity: 0.08 },
        markLine: {
          silent: true,
          symbol: 'none',
          label: { show: false },
          data: [{ yAxis: 0 }],
          lineStyle: { color: '#94a3b8', type: 'dashed' },
        },
      },
    ],
  }
  return useChart(option, [data], height)
}

function Card({ title, asOf, icon, children, className = '' }: { title: string; asOf?: string; icon: React.ReactNode; children: React.ReactNode; className?: string }) {
  return (
    <section className={`rounded-lg border border-border bg-surface p-4 ${className}`}>
      <header className="flex items-center justify-between">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <span className="text-accent">{icon}</span>
          {title}
        </h3>
        {asOf && <span className="text-[10px] text-muted">数据截至 {asOf}</span>}
      </header>
      <div className="mt-3 text-sm leading-relaxed">{children}</div>
    </section>
  )
}

function KV({ k, v, tone }: { k: string; v: string; tone?: 'up' | 'down' }) {
  return (
    <div className="flex justify-between gap-2">
      <span className="text-muted">{k}</span>
      <span
        className={`font-mono ${
          tone === 'up' ? 'text-red-600 dark:text-red-400' : tone === 'down' ? 'text-green-600 dark:text-green-400' : 'text-foreground'
        }`}
      >
        {v}
      </span>
    </div>
  )
}

/** 今日焦点条 — 5 秒扫页拿到一句话结论 (零预测性铁律: 只陈述状态, 不判断方向)。
 *  聚合温度计 (趋势位置/领涨领跌/量能) + 情绪阶段 + 风格罗盘分位, 全部复用既有
 *  query 缓存 (['market-thermometer'] / ['market-sentiment',1] / ['market-style-compass',250])。 */
function DigestStrip() {
  const q = useQuery({
    queryKey: ['market-thermometer'],
    queryFn: () => api.marketThermometer(),
    staleTime: 5 * 60 * 1000,
  })
  const sentQ = useQuery({
    queryKey: ['market-sentiment', 1],
    queryFn: () => api.marketSentiment(1),
    staleTime: 5 * 60 * 1000,
  })
  const compassQ = useQuery({
    queryKey: ['market-style-compass', 250],
    queryFn: () => api.marketStyleCompass(250),
    staleTime: 5 * 60 * 1000,
    retry: false,
  })
  if (q.isLoading || q.isError || !q.data?.rows.length) return null
  const rows = q.data.rows
  const by1d = rows
    .filter((r) => r.pct_1d != null)
    .sort((a, b) => (b.pct_1d ?? 0) - (a.pct_1d ?? 0))
  const leader = by1d[0]
  const laggard = by1d[by1d.length - 1]
  const aboveMa20 = rows.filter((r) => (r.ma20_dev ?? 0) > 0).length
  const extremeLow = rows.filter((r) => r.amt_level === 'extreme_low').length
  const extremeHigh = rows.filter((r) => r.amt_level === 'extreme_high').length
  const sh = rows.find((r) => r.symbol === '000001.SH')
  const small = rows.find((r) => r.symbol === '932000.SH')
  const large = rows.find((r) => r.symbol === '000300.SH')
  const style20 =
    small?.pct_20d != null && large?.pct_20d != null ? small.pct_20d - large.pct_20d : null
  const items: string[] = []
  // ① 趋势位置 — 交易员第一眼: 指数在生命线上还是线下
  if (sh?.ma20_dev != null) {
    items.push(`上证 MA20${sh.ma20_dev >= 0 ? '上方' : '下方'} ${fmtPct(sh.ma20_dev)}`)
  }
  if (leader && leader !== laggard) {
    items.push(`领涨 ${leader.name} ${fmtPct(leader.pct_1d)}`)
    items.push(`领跌 ${laggard.name} ${fmtPct(laggard.pct_1d)}`)
  }
  items.push(`站上20日线 ${aboveMa20}/${rows.length}`)
  items.push(
    extremeLow >= 2
      ? `${extremeLow} 只宽基极端缩量`
      : extremeHigh >= 2
        ? `${extremeHigh} 只宽基极端放量`
        : '量能常态区间',
  )
  if (style20 != null) items.push(`小盘20日相对大盘 ${fmtPct(style20)}`)
  // ② 情绪阶段 — regime 口径的状态标签 (冰点/回暖/亢奋…)
  const phase = sentQ.data?.current?.phase_label ?? sentQ.data?.current?.phase
  if (sentQ.data?.available && phase) items.push(`情绪阶段 ${phase}`)
  // ③ 风格罗盘分位 — 比值在近250日窗口内的位置, ≥80/≤20 = 风格走极端
  for (const [pair, label] of [
    [compassQ.data?.pairs.risk_appetite, '风险偏好'],
    [compassQ.data?.pairs.size_rotation, '大小盘'],
  ] as const) {
    if (pair?.available && pair.percentile != null) {
      const extreme = pair.percentile >= 80 || pair.percentile <= 20
      items.push(`${label} ${pair.percentile.toFixed(0)}% 分位${extreme ? '·风格极端' : ''}`)
    }
  }
  return (
    <div className="mx-5 mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-border bg-surface px-3 py-1.5 text-xs">
      <span className="flex items-center gap-1 font-medium text-foreground">
        <ClipboardList size={13} className="text-accent" />
        今日焦点
      </span>
      {items.map((t) => (
        <span key={t} className="text-foreground">
          {t}
        </span>
      ))}
      <span className="ml-auto text-[10px] text-muted">{q.data.as_of}</span>
    </div>
  )
}

/** 关键价位卡 — 次日计划用的价位地图: MA/250日高低/年内高低 + 现价距离 (只列事实)。 */
function LevelsCard({ levels, indexName }: { levels: MarketLevels; indexName?: string }) {
  return (
    <Card title={`关键价位${indexName ? ` · ${indexName}` : ''}`} asOf={levels.as_of} icon={<Crosshair size={15} />}>
      <div className="space-y-1">
        {levels.rows.map((r) => {
          const above = r.value > levels.close
          return (
            <div key={r.label} className="flex items-center justify-between gap-2">
              <span className="text-muted">
                {r.label}
                <span className={`ml-1.5 text-[10px] ${above ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>
                  {above ? '↑上方' : '↓下方'}
                </span>
              </span>
              <span className="font-mono text-foreground">
                {fmtNum(r.value)}
                <span className="ml-1.5 text-[10px] text-muted">{fmtPct(r.dist_pct)}</span>
              </span>
            </div>
          )
        })}
      </div>
      <p className="mt-2 text-[10px] text-muted">现价 {fmtNum(levels.close)} · 距离 = (现价−价位)/价位</p>
    </Card>
  )
}

/** 风格罗盘固定配色 — 线色即指数身份, 比值线沿用分子色 (语义一致)。 */
const COMPASS_COLORS: Record<string, string> = {
  '399975.SZ': '#e24b4a', // 证券公司 红
  '399986.SZ': '#1d9e75', // 中证银行 绿
  '932000.SH': '#f59e0b', // 中证2000 琥珀
  '000300.SH': '#8b5cf6', // 沪深300 紫
}

/** 风格罗盘 — 参考指数同基归一 + 券商/银行(风险偏好) 与 中证2000/沪深300(大小盘) 比值。
 *  徽章行先给结论 (谁强谁弱+分位), 图再给过程; 数据缺失时静默不占版面。 */
function StyleCompassSection() {
  const q = useQuery({
    queryKey: ['market-style-compass', 250],
    queryFn: () => api.marketStyleCompass(250),
    staleTime: 5 * 60 * 1000,
    retry: false,
  })
  const d = q.data
  if (q.isLoading || q.isError || !d) return null
  const badges = (['risk_appetite', 'size_rotation'] as const)
    .map((k) => d.pairs[k])
    .filter((p) => p.available)
  if (!d.overlay.available && badges.length === 0) return null
  return (
    <section className="rounded-lg border border-border bg-surface p-4">
      <header className="flex items-center justify-between">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <Compass size={15} className="text-accent" />
          风格罗盘 · 谁强谁弱一眼看懂
        </h3>
        <span className="text-[10px] text-muted">
          同基归一 (窗口首日=100) · 比值线=分子/分母 rebased 100 · 截至 {d.as_of || '—'}
        </span>
      </header>
      {badges.length > 0 && (
        <>
          <div className={`mt-2 grid gap-2 ${badges.length === 2 ? 'md:grid-cols-2' : ''}`}>
            {badges.map((p) => (
              <CompassBadge key={p.label} pair={p} />
            ))}
          </div>
          <p className="mt-1.5 text-[10px] text-muted">
            分位 = 当前比值在近250日中的位置: ≥80% 或 ≤20% 表示风格已走到窗口期极端 (拥挤), 50% = 风格均衡;
            指针偏向哪侧 = 近20日哪侧占优。
          </p>
        </>
      )}
      {d.overlay.available && <CompassChart data={d} height={320} />}
    </section>
  )
}

/** 风格天平徽章 — 指针位置=窗口内分位, 偏向强的一侧; 红涨绿跌, 分位极端时强调。 */
function CompassBadge({ pair }: { pair: MarketStyleCompassPair }) {
  const numChg = pair.num_chg_pct ?? 0
  const denChg = pair.den_chg_pct ?? 0
  const numStronger = numChg >= denChg
  const pct = pair.percentile ?? 50
  const extreme = pct >= 80 || pct <= 20
  const upCls = 'text-red-600 dark:text-red-400'
  const dnCls = 'text-green-600 dark:text-green-400'
  const strongColor = numStronger ? COMPASS_COLORS[pair.numerator.symbol] : COMPASS_COLORS[pair.denominator.symbol]
  return (
    <div className="rounded-md border border-border px-3 py-2 text-xs">
      <div className="flex items-center justify-between gap-2">
        <span className="flex min-w-0 items-center gap-1.5">
          <span className="shrink-0 font-medium text-foreground">{pair.left}</span>
          <span className={`truncate font-mono ${denChg >= 0 ? upCls : dnCls}`}>
            {pair.denominator.name} {fmtPct(pair.den_chg_pct)}
          </span>
        </span>
        <span className="shrink-0 text-[10px] text-muted">{pair.label}</span>
        <span className="flex min-w-0 items-center gap-1.5">
          <span className={`truncate font-mono ${numChg >= 0 ? upCls : dnCls}`}>
            {pair.numerator.name} {fmtPct(pair.num_chg_pct)}
          </span>
          <span className="shrink-0 font-medium text-foreground">{pair.right}</span>
        </span>
      </div>
      <div className="relative mt-2 h-1.5 rounded bg-muted">
        <div className="absolute left-1/2 top-1/2 h-3 w-px -translate-y-1/2 bg-border" />
        <div
          className="absolute top-1/2 h-3.5 w-2 -translate-x-1/2 -translate-y-1/2 rounded-sm"
          style={{ left: `${Math.min(Math.max(pct, 2), 98)}%`, background: strongColor }}
        />
      </div>
      <div className="mt-1.5 flex items-center justify-between text-[10px] text-muted">
        <span>
          近20日{' '}
          <span className={numStronger ? upCls : dnCls}>
            {numStronger ? `${pair.right} (分子) 占优` : `${pair.left} (分母) 占优`}
          </span>
        </span>
        <span className={extreme ? 'font-medium text-foreground' : ''}>
          窗口分位 <span className="font-mono">{pct.toFixed(0)}%</span>
          {extreme ? (pct >= 80 ? ' · 风格偏极端' : ' · 风格偏极端') : ''}
        </span>
      </div>
    </div>
  )
}

/** 罗盘主图 — 上 grid 四指数同基归一 (谁在上面谁是强风格), 下 grid 风格比值+MA20, tooltip 联动。 */
function CompassChart({ data: d, height = 320 }: { data: MarketStyleCompassResponse; height?: number }) {
  const theme = useTheme()
  const dates = d.overlay.dates
  // 仅收日期与叠加图完全对齐的比值进副图 (公共交易日契约), 防错位
  const chartPairs = (['risk_appetite', 'size_rotation'] as const)
    .map((k) => d.pairs[k])
    .filter(
      (p) =>
        p.available &&
        p.dates != null &&
        p.ratio != null &&
        p.dates.length === dates.length &&
        p.dates.length > 0 &&
        p.dates[0] === dates[0] &&
        p.dates[p.dates.length - 1] === dates[dates.length - 1],
    )
  const txtColor = theme === 'dark' ? '#fff' : '#27272A'
  const grids: object[] =
    chartPairs.length > 0
      ? [
          { left: 8, right: 16, top: 44, height: '58%' },
          { left: 8, right: 16, top: '76%', bottom: 22 },
        ]
      : [{ left: 8, right: 16, top: 44, bottom: 24 }]
  const xAxes = grids.map((_, i) => ({
    type: 'category' as const,
    gridIndex: i,
    data: dates,
    axisLabel: { show: i === grids.length - 1, formatter: (v: string) => v.slice(0, 7) },
  }))
  const markBase100 = {
    silent: true,
    symbol: 'none',
    label: { show: false },
    data: [{ yAxis: 100 }],
    lineStyle: { color: '#94a3b8', type: 'dashed' as const },
  }
  const series: object[] = []
  for (const [sym, values] of Object.entries(d.overlay.series)) {
    const color = COMPASS_COLORS[sym] ?? '#64748b'
    series.push({
      name: d.names[sym] ?? sym,
      type: 'line',
      xAxisIndex: 0,
      yAxisIndex: 0,
      data: values,
      showSymbol: false,
      lineStyle: { width: 1.6, color },
      itemStyle: { color },
      emphasis: { focus: 'series' },
      markLine: markBase100,
    })
  }
  chartPairs.forEach((p) => {
    const color = COMPASS_COLORS[p.numerator.symbol] ?? '#64748b'
    series.push({
      name: `${p.label} 比值`,
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: p.ratio,
      showSymbol: false,
      lineStyle: { width: 1.8, color },
      itemStyle: { color },
      markLine: markBase100,
    })
    series.push({
      name: `${p.label} MA20`,
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: p.ma20 ?? [],
      showSymbol: false,
      connectNulls: true,
      lineStyle: { width: 1, type: 'dashed' as const, opacity: 0.65, color },
      itemStyle: { color },
    })
  })
  const option: echarts.EChartsCoreOption = {
    animation: false,
    tooltip: { trigger: 'axis', axisPointer: { type: 'line' } },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    legend: { top: 0, type: 'scroll', textStyle: { color: txtColor } },
    grid: grids,
    xAxis: xAxes,
    yAxis: grids.map((_, i) => ({
      type: 'value',
      gridIndex: i,
      scale: true,
      splitLine: { lineStyle: { color: '#eef0f3' } },
    })),
    series,
  }
  return <div className="mt-3">{useChart(option, [d, theme], height)}</div>
}

/** 情绪摘要条 — 连板梯队/涨跌家数一行速览; regime 未回算时降级为提示。 */
function SentimentStrip() {  const q = useQuery({
    queryKey: ['market-sentiment', 1],
    queryFn: () => api.marketSentiment(1),
    staleTime: 5 * 60 * 1000,
  })
  if (q.isLoading) return null
  const d: MarketSentimentResponse | undefined = q.data
  if (!d || !d.available || !d.current) {
    return (
      <div className="mx-5 mt-3 rounded-md border border-dashed border-border px-3 py-1.5 text-xs text-muted">
        情绪周期未回算 — 可在「市场结构」Tab 触发重算后查看连板梯队情绪
      </div>
    )
  }
  const c = d.current
  const items: [string, string][] = [
    ['阶段', c.phase_label ?? c.phase ?? '—'],
    ['涨停', c.limit_up != null ? String(c.limit_up) : '—'],
    ['跌停', c.limit_down != null ? String(c.limit_down) : '—'],
    ['炸板', c.broken_limit != null ? String(c.broken_limit) : '—'],
    ['最高连板', c.max_consecutive != null ? String(c.max_consecutive) : '—'],
    ['首板', c.first_board != null ? String(c.first_board) : '—'],
    ['晋级率', c.promo_rate != null ? `${(c.promo_rate * 100).toFixed(0)}%` : '—'],
    ['封板率', c.seal_rate != null ? `${(c.seal_rate * 100).toFixed(0)}%` : '—'],
    ['上涨家数', c.up_count != null ? String(c.up_count) : '—'],
    ['下跌家数', c.down_count != null ? String(c.down_count) : '—'],
  ]
  return (
    <div className="mx-5 mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-border bg-surface px-3 py-1.5 text-xs">
      <span className="flex items-center gap-1 font-medium text-foreground">
        <Activity size={13} className="text-accent" />
        市场情绪
      </span>
      {items.map(([k, v]) => (
        <span key={k} className="text-muted">
          {k} <span className="font-mono text-foreground">{v}</span>
        </span>
      ))}
      <span className="ml-auto text-[10px] text-muted">{d.as_of}</span>
    </div>
  )
}

/** 温度计单元格 — 红涨绿跌 + 极值加底色强调 (醒目)。 */
function ThermoCell({ v, digits = 2, suffix = '%' }: { v: number | null; digits?: number; suffix?: string }) {
  if (v == null) return <td className="px-2 py-1.5 text-right font-mono text-muted">—</td>
  const strong = Math.abs(v) >= 3
  const color = v > 0 ? 'text-red-600 dark:text-red-400' : v < 0 ? 'text-green-600 dark:text-green-400' : 'text-foreground'
  const bg =
    v > 0
      ? `rgba(226,75,74,${Math.min(0.08 * Math.abs(v), 0.25)})`
      : v < 0
        ? `rgba(29,158,117,${Math.min(0.08 * Math.abs(v), 0.25)})`
        : undefined
  return (
    <td className="px-2 py-1.5 text-right font-mono" style={{ background: strong ? bg : undefined }}>
      <span className={color}>
        {v >= 0 ? '+' : ''}
        {v.toFixed(digits)}
        {suffix}
      </span>
    </td>
  )
}

/** 跨指数温度计热力表 — 9 宽基横向对比, 10 秒看清"钱在哪边"。 */
function ThermometerSection({
  selected,
  onSelect,
}: {
  selected?: string
  onSelect?: (symbol: string) => void
}) {
  const q = useQuery({
    queryKey: ['market-thermometer'],
    queryFn: () => api.marketThermometer(),
    staleTime: 5 * 60 * 1000,
  })
  if (q.isLoading) {
    return (
      <div className="h-[120px] grid place-items-center">
        <Loader2 className="h-5 w-5 animate-spin text-accent" />
      </div>
    )
  }
  if (q.isError || !q.data) return null
  const rows: MarketThermometerRow[] = q.data.rows
  return (
    <section className="rounded-lg border border-border bg-surface p-4">
      <header className="flex items-center justify-between">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <Thermometer size={15} className="text-accent" />
          跨指数温度计
        </h3>
        {q.data.as_of && <span className="text-[10px] text-muted">数据截至 {q.data.as_of}</span>}
      </header>
      <div className="mt-2 overflow-x-auto">
        <table className="w-full min-w-[860px] text-xs">
          <thead>
            <tr className="border-b border-border text-muted">
              <th className="px-2 py-1.5 text-left font-medium">指数</th>
              <th className="px-2 py-1.5 text-right font-medium">收盘</th>
              <th className="px-2 py-1.5 text-right font-medium">1日</th>
              <th className="px-2 py-1.5 text-right font-medium">5日</th>
              <th className="px-2 py-1.5 text-right font-medium">20日</th>
              <th className="px-2 py-1.5 text-right font-medium">60日</th>
              <th className="px-2 py-1.5 text-right font-medium">年初至今</th>
              <th className="px-2 py-1.5 text-right font-medium">距20日线</th>
              <th className="px-2 py-1.5 text-right font-medium">距60日线</th>
              <th className="px-2 py-1.5 text-right font-medium">距年线</th>
              <th className="px-2 py-1.5 text-right font-medium">20日波动</th>
              <th className="px-2 py-1.5 text-right font-medium">量能水位</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr
                key={r.symbol}
                onClick={onSelect ? () => onSelect(r.symbol) : undefined}
                className={`border-b border-border/40 ${
                  onSelect ? 'cursor-pointer hover:bg-base/60' : ''
                } ${selected === r.symbol ? 'bg-base' : ''}`}
                title={onSelect ? '点击查看该指数走势' : undefined}
              >
                <td className="px-2 py-1.5 text-foreground">
                  {r.name}
                  <span className="ml-1.5 font-mono text-[10px] text-muted">{r.symbol}</span>
                </td>
                <td className="px-2 py-1.5 text-right font-mono text-foreground">
                  {r.close == null ? '—' : r.close.toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                </td>
                <ThermoCell v={r.pct_1d} />
                <ThermoCell v={r.pct_5d} />
                <ThermoCell v={r.pct_20d} />
                <ThermoCell v={r.pct_60d} />
                <ThermoCell v={r.pct_ytd} />
                <ThermoCell v={r.ma20_dev} />
                <ThermoCell v={r.ma60_dev} />
                <ThermoCell v={r.ma250_dev} />
                <ThermoCell v={r.vol_20d_ann} digits={1} suffix="" />
                <td className="px-2 py-1.5 text-right font-mono">
                  {r.amt_pctile_250 == null ? (
                    <span className="text-muted">—</span>
                  ) : (
                    <span
                      className={
                        r.amt_level === 'extreme_high'
                          ? 'text-red-600 dark:text-red-400'
                          : r.amt_level === 'extreme_low'
                            ? 'text-green-600 dark:text-green-400'
                            : 'text-foreground'
                      }
                    >
                      {(r.amt_pctile_250 * 100).toFixed(0)}% {VOLUME_LEVEL_LABEL[r.amt_level ?? ''] ?? ''}
                    </span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-1 text-[10px] text-muted">
        量能水位 = 5日均额在近 250 日样本中的分位 · 底色深浅随幅度增强 (|值|≥3% 起显)
        {onSelect && ' · 点击行切换下方走势图'}
      </p>
    </section>
  )
}

function Body({
  data,
  indexName,
  selectedSymbol,
  onSelectSymbol,
}: {
  data: MarketOverviewResponse
  indexName?: string
  selectedSymbol?: string
  onSelectSymbol?: (symbol: string) => void
}) {
  const { price: p, ma20_streak: streak, volume: vol, czsc, upcoming, as_of, index_symbol } = data
  const chartTitle =
    data.scope === 'all'
      ? '全部历史走势'
      : data.scope === 'year'
        ? `${data.year} 年走势`
        : '近 250 日走势'
  return (
    <div className="flex flex-col gap-3 p-5">
      {/* ⓪ 跨指数温度计 — 9 宽基横向对比 (v4 新增首屏), 点击行联动下方走势图 */}
      <ThermometerSection selected={selectedSymbol} onSelect={onSelectSymbol} />

      {/* ① 价格走势 (全部/年份/近250日) — K线 + MA20/60 + 事件旗标 + 最新点标注 */}
      <section className="rounded-lg border border-border bg-surface p-4">
        <header className="flex items-center justify-between">
          <h3 className="text-sm font-medium text-foreground">
            {chartTitle} · {indexName ? `${indexName} (${index_symbol})` : index_symbol}
          </h3>
          <span className="text-[10px] text-muted">
            数据截至 {data.chart_window.end} · 旗标 = 政策事件 (hover 见详情)
          </span>
        </header>
        <div className="mt-2">
          <PriceChart data={data} />
        </div>
      </section>

      {/* ②③ 量能水位 + MA20 偏离 */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <section className="rounded-lg border border-border bg-surface p-4">
          <header className="flex items-center justify-between">
            <h3 className="text-sm font-medium text-foreground">量能水位</h3>
            {vol && (
              <span className="text-xs text-muted">
                250日分位 <span className="font-mono text-foreground">{(vol.percentile_250 * 100).toFixed(1)}%</span>
                <span
                  className={`ml-2 ${
                    vol.level === 'extreme_high'
                      ? 'text-red-600 dark:text-red-400'
                      : vol.level === 'extreme_low'
                        ? 'text-green-600 dark:text-green-400'
                        : 'text-foreground'
                  }`}
                >
                  {VOLUME_LEVEL_LABEL[vol.level] ?? vol.level}
                </span>
              </span>
            )}
          </header>
          <div className="mt-2">
            <VolumeChart data={data} />
          </div>
          {vol && (
            <p className="mt-1 text-xs text-muted">近 5 日日均成交额 {fmtAmount(vol.last_5d_amount)}</p>
          )}
        </section>

        <section className="rounded-lg border border-border bg-surface p-4">
          <header className="flex items-center justify-between">
            <h3 className="text-sm font-medium text-foreground">MA20 偏离走势</h3>
            <span className="text-xs text-muted">0 轴 = 20 日线</span>
          </header>
          <div className="mt-2">
            <DevChart data={data} />
          </div>
        </section>
      </div>

      {/* ④ 风格罗盘 (v6, 替代大小盘比价) — 徽章行给结论, 归一图+比值副图给过程; 数据缺失静默不占版面 */}
      <StyleCompassSection />

      {/* 文字态压缩为小卡 */}
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
        <Card title="当前状态" asOf={as_of} icon={<Gauge size={15} />}>
          <KV k="最新收盘" v={fmtNum(p.close)} />
          <KV k="当日涨跌" v={fmtPct(p.pct_change_pct)} tone={p.pct_change_pct == null ? undefined : p.pct_change_pct >= 0 ? 'up' : 'down'} />
          <KV k="距 20 日线" v={fmtPct(p.ma20_dev_pct)} tone={p.ma20_dev_pct == null ? undefined : p.ma20_dev_pct >= 0 ? 'up' : 'down'} />
          <KV k="距 60 日线" v={fmtPct(p.ma60_dev_pct)} tone={p.ma60_dev_pct == null ? undefined : p.ma60_dev_pct >= 0 ? 'up' : 'down'} />
          <KV k="距 250 日线" v={fmtPct(p.ma250_dev_pct)} tone={p.ma250_dev_pct == null ? undefined : p.ma250_dev_pct >= 0 ? 'up' : 'down'} />
        </Card>

        <Card title="均线状态" asOf={as_of} icon={streak?.above ? <TrendingUp size={15} /> : <TrendingDown size={15} />}>
          {streak ? (
            <>
              <KV k="收盘位置" v={streak.above ? '20 日线上方' : '20 日线下方'} tone={streak.above ? 'up' : 'down'} />
              <KV k="连续天数" v={`${streak.days} 个交易日`} />
            </>
          ) : (
            <p className="text-muted">均线暖机数据不足</p>
          )}
          <div className="my-2 border-t border-border/60" />
          <KV
            k="日线笔方向"
            v={czsc.daily_bi_direction === 'up' ? '向上' : czsc.daily_bi_direction === 'down' ? '向下' : '笔数据不足'}
            tone={czsc.daily_bi_direction === 'up' ? 'up' : czsc.daily_bi_direction === 'down' ? 'down' : undefined}
          />
        </Card>

        <Card title="临近事件 · 未来 7 天" asOf={as_of} icon={<CalendarDays size={15} />}>
          {upcoming.length ? (
            <ul className="space-y-1.5">
              {upcoming.map((u, i) => (
                <li key={`${u.date}-${i}`} className="flex justify-between gap-2">
                  <span className="text-foreground">{u.title}</span>
                  <span className="font-mono text-xs text-muted">{u.date}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-muted">未来 7 天无已知固定政策日历</p>
          )}
        </Card>

        {/* 关键价位 (v5) — 次日计划的价位地图, 随所选指数联动 */}
        {data.levels && <LevelsCard levels={data.levels} indexName={indexName} />}
      </div>
    </div>
  )
}

/** 「更新数据」按钮 — 手动触发研究指数日K同步 (与每日 17:00 自动刷新同一任务/单飞槽)。
 *  更新中禁用+转圈; 2s 轮询状态, 完成后失效全部 market 查询让各面板吃到新数据。
 *  自动刷新失败漏数据时的人工兜底入口。 */
function IndexRefreshButton() {
  const qc = useQueryClient()
  const [triggered, setTriggered] = useState(false)
  const seenRunningRef = useRef(false)
  const triggeredAtRef = useRef(0)
  const q = useQuery({
    queryKey: ['index-refresh-status'],
    queryFn: () => api.indexRefreshStatus(),
    refetchInterval: triggered ? 2000 : 30000,
    staleTime: 0,
  })
  // running=false 且未触发时也可能有别的任务在跑 (GET 已返回), 以服务端为准;
  // 触发后到首个 running=true 轮询之间用 triggered 兜底保持禁用。
  const running = q.data ? q.data.running : triggered
  useEffect(() => {
    if (q.data?.running) seenRunningRef.current = true
    if (!triggered) return
    // 完成判定: 见过 running=true 且现在 running=false → 失效 market 系列重拉
    if (seenRunningRef.current && q.data && !q.data.running) {
      setTriggered(false)
      seenRunningRef.current = false
      qc.invalidateQueries({ queryKey: ['market'] })
    } else if (Date.now() - triggeredAtRef.current > 10 * 60 * 1000) {
      // 10 分钟兜底解除禁用 (任务从未注册的异常路径)
      setTriggered(false)
      seenRunningRef.current = false
    }
  }, [q.data, triggered, qc])
  const onClick = async () => {
    setTriggered(true)
    triggeredAtRef.current = Date.now()
    try {
      await api.indexRefreshTrigger()
    } catch {
      // 409=已有任务在跑; 状态轮询会体现为更新中
    }
    q.refetch()
  }
  return (
    <button
      onClick={onClick}
      disabled={running}
      className="ml-auto inline-flex shrink-0 items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-muted hover:text-foreground disabled:opacity-50"
      title="手动拉取研究指数日K至最新交易日 (与每日 17:00 自动刷新同一任务)"
    >
      {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
      {running ? '更新中…' : '更新数据'}
      {!running && q.data?.last_finished && (
        <span className="hidden text-[10px] text-muted md:inline">上次 {q.data.last_finished.slice(5, 16)}</span>
      )}
    </button>
  )
}

export function MarketOverviewTab() {
  const theme = useTheme()
  const [symbol, setSymbol] = useState('000001.SH')
  const [scope, setScope] = useState<'all' | number>('all')
  const [years, setYears] = useState<number[]>([])
  const q = useQuery({
    queryKey: ['market-overview', symbol, scope],
    queryFn: () => api.marketOverview(symbol, scope),
    staleTime: 5 * 60 * 1000,
  })

  // 年份列表来自成功响应, 选择某年失败时仍保留上一次的列表可切回。
  useEffect(() => {
    const ys = q.data?.available_years
    if (ys && ys.length) setYears(ys)
  }, [q.data])

  const firstYear = years.length ? years[years.length - 1] : null
  const indexName = CORE_INDEX_OPTIONS.find((o) => o.symbol === symbol)?.name

  return (
    <div className="h-full overflow-y-auto">
      <div className="flex items-center gap-2 px-5 pt-4">
        <span className="text-xs text-muted">指数</span>
        <select
          value={symbol}
          onChange={(e) => setSymbol(e.target.value)}
          className="rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground"
          style={{ colorScheme: theme }}
        >
          {CORE_INDEX_OPTIONS.map((o) => (
            <option key={o.symbol} value={o.symbol}>
              {o.name}
            </option>
          ))}
        </select>
        <span className="ml-2 text-xs text-muted">时间范围</span>
        <select
          value={scope === 'all' ? 'all' : String(scope)}
          onChange={(e) => {
            const v = e.target.value
            setScope(v === 'all' ? 'all' : Number(v))
          }}
          className="rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground"
          style={{ colorScheme: theme }}
        >
          <option value="all">{firstYear ? `全部 (自 ${firstYear} 上市)` : '全部'}</option>
          {years.map((y) => (
            <option key={y} value={y}>
              {y} 年
            </option>
          ))}
        </select>
        {q.isFetching && <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />}
        <IndexRefreshButton />
      </div>

      {q.isLoading ? (
        <div className="h-[200px] grid place-items-center">
          <Loader2 className="h-6 w-6 animate-spin text-accent" />
        </div>
      ) : q.isError ? (
        <div className="px-8 py-10 text-center">
          <p className="text-sm text-red-600 dark:text-red-400">
            总览快照加载失败 ({q.error instanceof Error ? q.error.message : '未知错误'})
            <button className="ml-2 text-accent underline" onClick={() => q.refetch()}>
              重试
            </button>
          </p>
        </div>
      ) : q.data ? (
        <>
          <DigestStrip />
          <SentimentStrip />
          <Body
            data={q.data}
            indexName={indexName}
            selectedSymbol={symbol}
            onSelectSymbol={setSymbol}
          />
        </>
      ) : null}
    </div>
  )
}
