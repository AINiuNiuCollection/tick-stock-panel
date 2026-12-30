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
import { Activity, CalendarDays, ClipboardList, Compass, Crosshair, Gauge, HelpCircle, Loader2, RefreshCw, Scale, Thermometer, TrendingDown, TrendingUp } from 'lucide-react'
import {
  api,
  type MarketLevels,
  type MarketOverviewResponse,
  type MarketSentimentResponse,
  type MarketSpreadAnalysisParams,
  type MarketSpreadAnalysisResponse,
  type MarketSpreadSignalSource,
  type MarketSpreadTenor,
  type MarketStyleCompassPair,
  type MarketStyleCompassResponse,
  type MarketThermometerRow,
} from '@/lib/api'
import { useTheme } from '@/lib/theme'
import ValuationTimingPanel from './ValuationTimingPanel'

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
  const spreadQ = useQuery({
    queryKey: ['market-equity-bond-spread'],
    queryFn: () => api.marketEquityBondSpread(),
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
  // ④ 股债利差 — 沪深300 盈利收益率口径 (5年分位, 样本不足不出分位)
  const spread = spreadQ.data
  if (spread?.current.erp_pe_pp != null) {
    const p5 = spread.stats.erp_pe['5y']?.percentile
    items.push(
      `股债利差 ${spread.current.erp_pe_pp.toFixed(2)}pp${p5 != null ? ` · 5年分位 ${(p5 * 100).toFixed(0)}%` : ''}`,
    )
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

type SpreadRangeKey = 'all' | '10y' | '5y' | '3y' | '1y'
const SPREAD_RANGE_DAYS: Record<Exclude<SpreadRangeKey, 'all'>, number> = {
  '1y': 365,
  '3y': 365 * 3,
  '5y': 365 * 5,
  '10y': 365 * 10,
}
const SPREAD_RANGE_OPTIONS: [SpreadRangeKey, string][] = [
  ['all', '全部'],
  ['10y', '10年'],
  ['5y', '5年'],
  ['3y', '3年'],
  ['1y', '1年'],
]
const SPREAD_TENOR_OPTIONS: [MarketSpreadTenor, string][] = [
  ['10y', '盈利收益率 − 10年国债'],
  ['5y', '盈利收益率 − 5年国债'],
  ['30y', '盈利收益率 − 30年国债'],
]
const SPREAD_SOURCE_OPTIONS: [MarketSpreadSignalSource, string][] = [
  ['all', '全部信号'],
  ['fixed', '固定值上穿'],
  ['band', '轨道信号'],
]
const SPREAD_MEAN_YEAR_OPTIONS = [1, 2.5, 5]
const SPREAD_DEFAULT_PARAMS: MarketSpreadAnalysisParams = {
  tenor: '10y',
  threshold: 6.0,
  pullback: 0.5,
  reversal_pct: 20,
  mean_years: 2.5,
  upper_sigma: 2.0,
  lower_sigma: 2.0,
  source: 'all',
}
const SPREAD_SIGNAL_TYPE_LABEL: Record<string, string> = {
  fixed_up: '上穿固定值',
  upper_band_up: '上穿上轨',
  lower_band_down: '下穿下轨',
}

/** 区间预设 → dataZoom 起始百分比 (按末日期向前推 N 个自然年) */
function spreadZoomStart(dates: string[], range: SpreadRangeKey): number {
  if (range === 'all' || dates.length === 0) return 0
  const last = new Date(dates[dates.length - 1]).getTime()
  const cutoff = last - SPREAD_RANGE_DAYS[range] * 86400000
  const idx = dates.findIndex((d) => new Date(d).getTime() >= cutoff)
  return idx <= 0 ? 0 : (idx / dates.length) * 100
}

function SpreadSlider({
  label,
  value,
  min,
  max,
  step,
  valueText,
  onChange,
}: {
  label: string
  value: number
  min: number
  max: number
  step: number
  valueText: string
  onChange: (v: number) => void
}) {
  return (
    <label className="flex items-center gap-1.5 text-xs">
      <span className="whitespace-nowrap text-muted">{label}</span>
      <input
        type="range"
        min={min}
        max={max}
        step={step}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        className="min-w-0 flex-1 accent-blue-500"
      />
      {/* 数值紧邻进度条右端 (固定宽度保证同排滑块等宽, text-left 避免右侧留白) */}
      <span className="w-20 shrink-0 whitespace-nowrap text-left font-mono text-foreground">
        {valueText}
      </span>
    </label>
  )
}

/** 股债利差 (沪深300 ERP) — 上下双图: 上沪深300, 下盈利收益率利差 + 均线/上下轨 + 信号/顶底标记。
 *  零预测性: 只呈现当前值/分位/信号统计事实, 不给方向判断。 */
function SpreadChart({
  data,
  range,
  logScale,
  showDateLabels,
  showMarkers,
}: {
  data: MarketSpreadAnalysisResponse
  range: SpreadRangeKey
  logScale: boolean
  showDateLabels: boolean
  showMarkers: boolean
}) {
  const theme = useTheme()
  const isDark = theme === 'dark'
  const s = data.series
  const dates = s.dates
  // 画布不吃 CSS 变量 — 曲线/坐标/提示框全部按当前背景色取高对比度配色:
  // 暗底用浅色线 (近白), 亮底用深色线 (近黑), 避免与背景融为一体。
  const axisColor = isDark ? '#3f3f46' : '#dbe2ea'
  const labelColor = isDark ? '#94a3b8' : '#64748b'
  const erpColor = '#e24b4a'
  const meanColor = isDark ? '#cbd5e1' : '#334155'
  const upperColor = '#f59e0b'
  const lowerColor = '#3b82f6'
  const closeColor = isDark ? '#f8fafc' : '#0f172a'
  const labelBg = isDark ? 'rgba(24,24,27,0.85)' : 'rgba(255,255,255,0.92)'
  const tooltipBg = isDark ? 'rgba(24,24,27,0.96)' : 'rgba(255,255,255,0.98)'
  const tooltipBorder = isDark ? 'rgba(255,255,255,0.12)' : 'rgba(15,23,42,0.12)'
  const tooltipText = isDark ? '#e5e7eb' : '#0f172a'

  // 固定 left/right (不用 containLabel): 上下两 grid 绘图区宽度必须一致,
  // 否则 axisPointer.link 的虚线在两幅图上不会落在同一垂直线上。
  const grids = [
    { left: 64, right: 18, top: 32, height: '30%' },
    { left: 64, right: 18, top: '46%', bottom: 58 },
  ]
  const xAxes = grids.map((_, i) => ({
    type: 'category' as const,
    gridIndex: i,
    data: dates,
    boundaryGap: false,
    axisTick: { show: false },
    axisLine: { lineStyle: { color: axisColor } },
    axisLabel: {
      show: i === 1,
      color: labelColor,
      fontSize: 10,
      formatter: (v: string) => (range === '1y' || range === '3y' ? v.slice(0, 10) : v.slice(0, 7)),
    },
    axisPointer: { label: { show: false } },
  }))
  const yAxes = [
    {
      type: logScale ? ('log' as const) : ('value' as const),
      gridIndex: 0,
      scale: true,
      name: '沪深300',
      nameTextStyle: { color: labelColor, fontSize: 10, align: 'left' as const },
      axisLabel: { color: labelColor, fontSize: 10 },
      splitLine: { lineStyle: { color: axisColor } },
    },
    {
      type: 'value' as const,
      gridIndex: 1,
      scale: true,
      name: '盈利收益率利差（%）',
      nameTextStyle: { color: labelColor, fontSize: 10, align: 'left' as const },
      axisLabel: { color: labelColor, fontSize: 10 },
      splitLine: { lineStyle: { color: axisColor } },
    },
  ]

  const zoomStart = spreadZoomStart(dates, range)
  const zoom = { start: zoomStart, end: 100 }

  const series: object[] = []
  // 上: 沪深300
  series.push({
    name: '沪深300',
    type: 'line',
    xAxisIndex: 0,
    yAxisIndex: 0,
    data: s.hs300_close,
    showSymbol: false,
    connectNulls: true,
    lineStyle: { width: 1.5, color: closeColor },
    itemStyle: { color: closeColor },
    z: 3,
  })

  // 下: 上下轨填充 + 轨线 + 均线
  const bandData = s.upper.map((u, i) =>
    u == null || s.lower[i] == null ? null : Math.round((u - (s.lower[i] as number)) * 1000) / 1000,
  )
  series.push(
    {
      name: '__band_lower',
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: s.lower,
      stack: 'band',
      showSymbol: false,
      connectNulls: false,
      silent: true,
      lineStyle: { width: 1, color: lowerColor, type: 'dashed', opacity: 0.85 },
      itemStyle: { color: lowerColor },
      z: 1,
    },
    {
      name: '__band_fill',
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: bandData,
      stack: 'band',
      showSymbol: false,
      connectNulls: false,
      silent: true,
      lineStyle: { width: 0, opacity: 0 },
      areaStyle: { color: theme === 'dark' ? 'rgba(245,158,11,0.10)' : 'rgba(245,158,11,0.08)' },
      z: 1,
    },
    {
      name: '__band_upper',
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: s.upper,
      showSymbol: false,
      connectNulls: false,
      silent: true,
      lineStyle: { width: 1, color: upperColor, type: 'dashed', opacity: 0.85 },
      itemStyle: { color: upperColor },
      z: 2,
    },
    {
      name: '均线',
      type: 'line',
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: s.mean,
      showSymbol: false,
      connectNulls: false,
      lineStyle: { width: 1.3, color: meanColor },
      itemStyle: { color: meanColor },
      z: 3,
    },
  )

  // 下: 利差主线 + 信号线/重新计数线
  const rearm = data.params.threshold - data.params.pullback
  const markLabelBase = {
    position: 'insideStartTop' as const,
    fontSize: 10,
    padding: [2, 4] as [number, number],
    borderRadius: 3,
    backgroundColor: labelBg,
  }
  series.push({
    name: '盈利收益率利差',
    type: 'line',
    xAxisIndex: 1,
    yAxisIndex: 1,
    data: s.erp,
    showSymbol: false,
    lineStyle: { width: 1.6, color: erpColor },
    itemStyle: { color: erpColor },
    markLine: {
      silent: true,
      symbol: 'none',
      data: [
        {
          yAxis: data.params.threshold,
          lineStyle: { color: '#ef4444', type: 'dashed', opacity: 0.55 },
          label: {
            ...markLabelBase,
            formatter: `信号 ${data.params.threshold.toFixed(1)}%`,
            color: '#ef4444',
          },
        },
        {
          yAxis: rearm,
          lineStyle: { color: labelColor, type: 'dashed', opacity: 0.65 },
          label: { ...markLabelBase, formatter: `重新计数 ${rearm.toFixed(1)}%`, color: labelColor },
        },
      ],
    },
    z: 4,
  })

  // 标记: 信号日 + 利差见顶 (顶) + 指数底部 (底)
  if (showMarkers) {
    // 信号日统一用红色圆点 + 反色描边: 利差主线本身是红色, 同色菱形会融为一体;
    // 圆点随后端返回的 signals 动态重算 (参数/信号来源变化时自动增减)。
    const signalColor = '#ef4444'
    const signalRing = isDark ? '#f8fafc' : '#0f172a'
    const signalPoints = s.signals
      .filter((sig) => sig.erp != null)
      .map((sig) => ({
        value: [sig.date, sig.erp],
        itemStyle: { color: signalColor, borderColor: signalRing, borderWidth: 1.5 },
      }))
    if (signalPoints.length) {
      series.push({
        name: '信号',
        type: 'scatter',
        xAxisIndex: 1,
        yAxisIndex: 1,
        data: signalPoints,
        symbol: 'circle',
        symbolSize: 10,
        silent: true,
        z: 9,
      })
    }
    const peakMap = new Map<string, number>()
    const bottomMap = new Map<string, number>()
    for (const sig of s.signals) {
      if (sig.peak_date && !peakMap.has(sig.peak_date)) {
        const idx = dates.indexOf(sig.peak_date)
        const v = idx >= 0 ? s.erp[idx] : null
        if (v != null) peakMap.set(sig.peak_date, v)
      }
      if (sig.bottom_date && !bottomMap.has(sig.bottom_date)) {
        const idx = dates.indexOf(sig.bottom_date)
        const v = idx >= 0 ? s.hs300_close[idx] : null
        if (v != null) bottomMap.set(sig.bottom_date, v)
      }
    }
    if (peakMap.size) {
      series.push({
        name: '利差见顶',
        type: 'scatter',
        xAxisIndex: 1,
        yAxisIndex: 1,
        data: Array.from(peakMap.entries()).map(([d, v]) => ({ value: [d, v] })),
        symbol: 'triangle',
        symbolSize: 10,
        symbolRotate: 180,
        itemStyle: { color: upperColor },
        label: {
          show: showDateLabels,
          position: 'top',
          formatter: (p: any) => String(p.value?.[0] ?? ''),
          fontSize: 9,
          color: upperColor,
          backgroundColor: labelBg,
          padding: [1, 3],
          borderRadius: 2,
        },
        silent: true,
        z: 7,
      })
    }
    if (bottomMap.size) {
      series.push({
        name: '指数底部',
        type: 'scatter',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: Array.from(bottomMap.entries()).map(([d, v]) => ({ value: [d, v] })),
        symbol: 'triangle',
        symbolSize: 10,
        itemStyle: { color: '#1d9e75' },
        label: {
          show: showDateLabels,
          position: 'bottom',
          formatter: (p: any) => String(p.value?.[0] ?? ''),
          fontSize: 9,
          color: '#1d9e75',
          backgroundColor: labelBg,
          padding: [1, 3],
          borderRadius: 2,
        },
        silent: true,
        z: 7,
      })
    }
  }

  const fmt2 = (v: number | null | undefined) => (v == null ? '—' : Number(v).toFixed(2))
  const signalByDate = new Map(s.signals.map((sig) => [sig.date, sig]))
  const tooltipFormatter = (params: any) => {
    const arr = Array.isArray(params) ? params : [params]
    const anchor = arr.find((p: any) => p?.seriesName === '盈利收益率利差') ?? arr[0]
    const date = anchor?.axisValue ?? anchor?.name
    let idx = typeof anchor?.dataIndex === 'number' ? anchor.dataIndex : -1
    if ((idx < 0 || dates[idx] !== date) && typeof date === 'string') idx = dates.indexOf(date)
    if (idx == null || idx < 0) return ''
    const rows: string[] = []
    const add = (label: string, value: string, color?: string) =>
      rows.push(
        `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${labelColor}">${
          color
            ? `<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:${color};margin-right:4px"></span>`
            : ''
        }${label}</span><span style="font-family:ui-monospace,monospace">${value}</span></div>`,
      )
    add('沪深300', fmt2(s.hs300_close[idx]))
    add('盈利收益率利差', s.erp[idx] == null ? '—' : `${fmt2(s.erp[idx])}%`, erpColor)
    add(data.params.tenor_label, s.yield[idx] == null ? '—' : `${fmt2(s.yield[idx])}%`)
    add('均线', s.mean[idx] == null ? '—' : `${fmt2(s.mean[idx])}%`, meanColor)
    add('上轨', s.upper[idx] == null ? '—' : `${fmt2(s.upper[idx])}%`, upperColor)
    add('下轨', s.lower[idx] == null ? '—' : `${fmt2(s.lower[idx])}%`, lowerColor)
    const sig = signalByDate.get(dates[idx])
    if (sig) add('信号', sig.types.map((t) => SPREAD_SIGNAL_TYPE_LABEL[t] ?? t).join(' / '), erpColor)
    return `<div style="min-width:200px;font-size:12px;line-height:1.65"><div style="margin-bottom:4px;font-weight:500">${dates[idx]}</div>${rows.join('')}</div>`
  }

  const option: echarts.EChartsCoreOption = {
    animation: false,
    axisPointer: {
      link: [{ xAxisIndex: 'all' }],
      lineStyle: { color: labelColor, type: 'dashed', width: 1 },
    },
    tooltip: {
      trigger: 'axis',
      confine: true,
      backgroundColor: tooltipBg,
      borderColor: tooltipBorder,
      textStyle: { color: tooltipText, fontSize: 12 },
      axisPointer: { type: 'line', lineStyle: { color: labelColor, type: 'dashed', width: 1 } },
      formatter: tooltipFormatter,
    },
    legend: { show: false },
    grid: grids,
    xAxis: xAxes,
    yAxis: yAxes,
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], ...zoom },
      {
        type: 'slider',
        xAxisIndex: [0, 1],
        ...zoom,
        bottom: 8,
        height: 16,
        borderColor: 'transparent',
        backgroundColor: isDark ? '#18181b' : '#f4f4f5',
        fillerColor: 'rgba(148,163,184,0.18)',
        handleStyle: { color: labelColor },
        textStyle: { color: labelColor, fontSize: 10 },
      },
    ],
    series,
  }
  return useChart(option, [data, theme, range, logScale, showDateLabels, showMarkers], 520)
}

function EquityBondSpreadSection() {
  const theme = useTheme()
  const qc = useQueryClient()
  const [refreshing, setRefreshing] = useState(false)
  const [refreshErrors, setRefreshErrors] = useState<string[]>([])
  const [params, setParams] = useState<MarketSpreadAnalysisParams>(SPREAD_DEFAULT_PARAMS)
  const [debouncedParams, setDebouncedParams] =
    useState<MarketSpreadAnalysisParams>(SPREAD_DEFAULT_PARAMS)
  const [range, setRange] = useState<SpreadRangeKey>('all')
  const [logScale, setLogScale] = useState(false)
  const [showDateLabels, setShowDateLabels] = useState(true)
  const [showMarkers, setShowMarkers] = useState(true)
  const [helpOpen, setHelpOpen] = useState(false)

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedParams(params), 250)
    return () => window.clearTimeout(timer)
  }, [params])

  const q = useQuery({
    queryKey: ['market-equity-bond-spread-analysis', debouncedParams],
    queryFn: () => api.marketEquityBondSpreadAnalysis(debouncedParams),
    staleTime: 5 * 60 * 1000,
    retry: false,
    placeholderData: (prev) => prev,
  })

  const onRefresh = async () => {
    setRefreshing(true)
    setRefreshErrors([])
    try {
      const res = await api.marketEquityBondSpreadRefresh()
      setRefreshErrors(res.errors ?? [])
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['market-equity-bond-spread'] }),
        qc.invalidateQueries({ queryKey: ['market-equity-bond-spread-analysis'] }),
      ])
    } catch {
      // request() 已弹错误提示
    } finally {
      setRefreshing(false)
    }
  }

  const updateParam = <K extends keyof MarketSpreadAnalysisParams>(
    key: K,
    value: MarketSpreadAnalysisParams[K],
  ) => setParams((prev) => ({ ...prev, [key]: value }))

  const selectCls = 'rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground'
  const refreshBtn = (
    <button
      onClick={onRefresh}
      disabled={refreshing}
      className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-muted hover:text-foreground disabled:opacity-50"
      title="重新抓取 Betalpha 沪深300 PE_TTM / 股息率快照 / 沪深300收盘 + 东财 5/10/30Y 国债收益率 (与每日 17:05 自动刷新同一函数)"
    >
      {refreshing ? (
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
      ) : (
        <RefreshCw className="h-3.5 w-3.5" />
      )}
      {refreshing ? '刷新中…' : '刷新'}
    </button>
  )
  const header = (
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
        <Scale size={15} className="text-accent" />
        股债利差 · 沪深300
      </h3>
      <div className="flex flex-wrap items-center gap-2">
        {q.data && (
          <span className="text-[10px] text-muted">
            日度数据：{q.data.coverage.start} 至 {q.data.coverage.end}
          </span>
        )}
        <button
          type="button"
          aria-pressed={helpOpen}
          aria-label="查看股债利差指标说明"
          title="查看股债利差指标说明"
          onClick={() => setHelpOpen((v) => !v)}
          className={`inline-flex h-7 w-7 items-center justify-center rounded border transition-colors ${
            helpOpen
              ? 'border-accent/40 bg-accent/10 text-accent'
              : 'border-border bg-base text-secondary hover:text-foreground'
          }`}
        >
          <HelpCircle className="h-3.5 w-3.5" />
        </button>
        {refreshBtn}
      </div>
    </header>
  )
  const helpPanel = helpOpen ? (
    <div className="mt-3 rounded-md border border-border bg-base p-3 text-[11px] leading-relaxed text-secondary">
      <div className="mb-1.5 font-medium text-foreground">指标说明</div>
      <div className="grid grid-cols-1 gap-x-6 gap-y-1.5 md:grid-cols-2">
        <div>
          <b className="text-foreground">利差口径</b>：
          <span className="font-mono">1 / PE_TTM × 100 − N年期国债收益率</span>，N 可选 5/10/30
          年（默认 10 年）。把沪深300看作一家公司，<span className="font-mono">1 / PE_TTM</span>{' '}
          是盈利回报率（盈利收益率），减去无风险利率就是投资股票相对买国债多拿的「风险补偿」。数值越高，股票相对债券越便宜。
        </div>
        <div>
          <b className="text-foreground">信号：利差上穿</b>：利差从前一日低于阈值变为当日不低于阈值时触发「上穿固定值」信号（默认
          6.0%）。<b className="text-foreground">再次触发所需回撤</b>：信号触发后，利差须回落至触发线下方且距离超过该回撤（默认
          0.5 个百分点，即回到 5.5% 以下）才重新计数，避免同一轮上升反复触发。
        </div>
        <div>
          <b className="text-foreground">轨道信号与均值周期</b>：均线 = 利差在所选周期（默认 2.5 年 ≈ 625
          个交易日）的滚动均值；σ 为该周期样本标准差（n−1）。<b className="text-foreground">上穿上轨</b> =
          利差上穿「均线 + 上轨σ」；<b className="text-foreground">下穿下轨</b> =
          利差下穿「均线 − 下轨σ」。周期未满时不计算轨道，也不触发轨道信号。上穿上轨后须回落至轨道下方、下穿下轨后须回升至轨道上方且距离超过回撤才重新计数。
        </div>
        <div>
          <b className="text-foreground">同日合并与信号来源</b>：同一交易日触发多类信号合并为 1
          个信号日；各类型独立计数。信号来源可选「全部信号 / 固定值上穿 / 轨道信号」，用于筛选参与统计与图上标记的信号。
        </div>
        <div>
          <b className="text-foreground">最新利差与历史分位</b>：最新交易日的利差；历史分位 = 当前值在全历史有效样本中「严格小于」的占比，0%
          = 历史最低，100% = 历史最高。
        </div>
        <div>
          <b className="text-foreground">信号次数 / 已反转 / 不同底部</b>：信号次数为合并后的信号日数；已反转 =
          信号后指数先跌至最低点、自该最低点收盘涨幅达到「反转」阈值（默认 20%）的信号数；不同底部 =
          各信号信号后最低点日期去重后的数量。
        </div>
        <div>
          <b className="text-foreground">到见顶的中位数</b>：到见顶指「利差见顶」——信号日到本轮反转确认日（未反转则取至数据末日）
          之间利差最高点所在日的交易日数；展示中位数与最短/最长。
        </div>
        <div>
          <b className="text-foreground">信号后跌幅中位数</b>：信号日收盘至信号后最低点收盘的跌幅（%），仅统计已反转信号；展示中位数与最深值。
        </div>
        <div>
          <b className="text-foreground">图表标记与日期标注</b>：红色圆点标记为信号日（悬停显示信号类型：上穿固定值 / 上穿上轨 / 下穿下轨，随参数与信号来源动态更新）；「利差见顶」标记利差最高点，「指数底部」标记沪深300最低点。「日期标注」控制顶底标记是否显示日期；「隐藏标记」控制是否显示全部信号与顶底标记。
        </div>
        <div>
          <b className="text-foreground">区间按钮与对数坐标</b>：全部 / 10年 / 5年 / 3年 / 1年快速切换观察窗口；「对数坐标」切换上方沪深300纵轴为对数刻度；图下方滑块可拖动或框选任意区间。
        </div>
        <div>
          <b className="text-foreground">数据来源与口径边界</b>：PE_TTM 来自 Betalpha 倍发金融数据库（2005-04-08
          起；未配置 BETALPHA_API_KEY 时回退中证指数官网 2011-06-28 起），5/10/30
          年国债来自东方财富数据中心，沪深300收盘来自中证指数官网。每日 17:05 自动刷新，也可点「刷新」手动更新。本页只呈现统计事实，不构成方向判断或投资建议。
        </div>
      </div>
    </div>
  ) : null

  if (q.isLoading) {
    return (
      <section className="rounded-lg border border-border bg-surface p-4">
        {header}
        {helpPanel}
        <div className="h-[100px] grid place-items-center">
          <Loader2 className="h-5 w-5 animate-spin text-accent" />
        </div>
      </section>
    )
  }
  if (q.isError || !q.data) {
    return (
      <section className="rounded-lg border border-dashed border-border bg-surface p-4">
        {header}
        {helpPanel}
        <p className="mt-2 text-xs text-muted">
          股债利差数据尚未生成 — 点击「刷新」抓取 (每日 17:05 也会自动更新)。
        </p>
      </section>
    )
  }

  const d = q.data
  const cur = d.current
  const st = d.stats
  const counts = d.signal_counts
  const pct = cur.percentile
  const fmtDays = (v: number) => (Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1))

  return (
    <section className="rounded-lg border border-border bg-surface p-4">
      {header}
      {helpPanel}
      <div className="mt-3 space-y-2">
        <div className="grid grid-cols-1 gap-2 xl:grid-cols-[minmax(210px,1.5fr)_repeat(3,minmax(190px,1fr))_auto] xl:items-center">
          <label className="flex items-center gap-2 text-xs">
            <span className="whitespace-nowrap text-muted">利差口径</span>
            <select
              value={params.tenor}
              onChange={(e) => updateParam('tenor', e.target.value as MarketSpreadTenor)}
              className={selectCls}
              style={{ colorScheme: theme }}
            >
              {SPREAD_TENOR_OPTIONS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <SpreadSlider
            label="信号：利差上穿"
            value={params.threshold}
            min={3}
            max={10}
            step={0.1}
            valueText={`${params.threshold.toFixed(1)}%`}
            onChange={(v) => updateParam('threshold', v)}
          />
          <SpreadSlider
            label="再次触发所需回撤"
            value={params.pullback}
            min={0}
            max={2}
            step={0.1}
            valueText={`${params.pullback.toFixed(1)} 个百分点`}
            onChange={(v) => updateParam('pullback', v)}
          />
          <SpreadSlider
            label="反转：从最低点涨幅达到"
            value={params.reversal_pct}
            min={5}
            max={50}
            step={1}
            valueText={`${params.reversal_pct.toFixed(0)}%`}
            onChange={(v) => updateParam('reversal_pct', v)}
          />
          <button
            type="button"
            onClick={() => setParams(SPREAD_DEFAULT_PARAMS)}
            className="rounded-md border border-border px-2.5 py-1 text-xs text-muted hover:text-foreground"
          >
            恢复默认
          </button>
        </div>
        <div className="grid grid-cols-1 gap-2 xl:grid-cols-[minmax(210px,1.5fr)_minmax(150px,1fr)_minmax(190px,1fr)_minmax(190px,1fr)] xl:items-center">
          <label className="flex items-center gap-2 text-xs">
            <span className="whitespace-nowrap text-muted">信号来源</span>
            <select
              value={params.source}
              onChange={(e) =>
                updateParam('source', e.target.value as MarketSpreadSignalSource)
              }
              className={selectCls}
              style={{ colorScheme: theme }}
            >
              {SPREAD_SOURCE_OPTIONS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2 text-xs">
            <span className="whitespace-nowrap text-muted">均值周期</span>
            <select
              value={String(params.mean_years)}
              onChange={(e) => updateParam('mean_years', Number(e.target.value))}
              className={selectCls}
              style={{ colorScheme: theme }}
            >
              {SPREAD_MEAN_YEAR_OPTIONS.map((y) => (
                <option key={y} value={String(y)}>
                  {y} 年
                </option>
              ))}
            </select>
          </label>
          <SpreadSlider
            label="上轨：均线加"
            value={params.upper_sigma}
            min={0.5}
            max={3}
            step={0.1}
            valueText={`${params.upper_sigma.toFixed(1)}σ`}
            onChange={(v) => updateParam('upper_sigma', v)}
          />
          <SpreadSlider
            label="下轨：均线减"
            value={params.lower_sigma}
            min={0.5}
            max={3}
            step={0.1}
            valueText={`${params.lower_sigma.toFixed(1)}σ`}
            onChange={(v) => updateParam('lower_sigma', v)}
          />
        </div>
      </div>
      <p className="mt-2 text-[11px] leading-relaxed text-muted">
        上穿固定值 {counts.fixed_up} 次，上穿上轨 {counts.upper_band_up} 次，下穿下轨{' '}
        {counts.lower_band_down} 次，同日合并，共 {counts.merged} 个信号日。σ
        为所选周期的标准差，周期未满时不计轨道信号。各类信号独立计数，上穿后须回落至触发线下方、下穿后须回升至触发线上方，距离超过设定回撤才可再次触发。所有信号均统计后续见顶与反转。
      </p>
      <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4">
        <div className="rounded-md border border-border px-3 py-2">
          <div className="text-[11px] text-muted">最新利差（{cur.date}）</div>
          <div className="mt-1 font-mono text-xl font-medium text-foreground">
            {cur.erp == null ? '—' : `${cur.erp.toFixed(2)}%`}
          </div>
          <div className="mt-1 text-[11px] text-muted">
            历史分位{' '}
            <span className="font-mono text-foreground">
              {pct == null ? '样本不足' : `${(pct * 100).toFixed(0)}%`}
            </span>
          </div>
        </div>
        <div className="rounded-md border border-border px-3 py-2">
          <div className="text-[11px] text-muted">信号次数</div>
          <div className="mt-1 font-mono text-xl font-medium text-foreground">
            {st.signal_count} 次
          </div>
          <div className="mt-1 text-[11px] text-muted">
            已反转 <span className="font-mono text-foreground">{st.reversed_count} 次</span>，共{' '}
            <span className="font-mono text-foreground">{st.distinct_bottoms}</span> 个不同底部
          </div>
        </div>
        <div className="rounded-md border border-border px-3 py-2">
          <div className="text-[11px] text-muted">到见顶的中位数</div>
          <div className="mt-1 font-mono text-xl font-medium text-foreground">
            {st.days_to_peak ? `${fmtDays(st.days_to_peak.median)} 个交易日` : '—'}
          </div>
          <div className="mt-1 text-[11px] text-muted">
            {st.days_to_peak
              ? `最短 ${st.days_to_peak.min}，最长 ${st.days_to_peak.max}`
              : '暂无信号'}
          </div>
        </div>
        <div className="rounded-md border border-border px-3 py-2">
          <div className="text-[11px] text-muted">信号后跌幅中位数</div>
          <div className="mt-1 font-mono text-xl font-medium text-foreground">
            {st.post_signal_drawdown
              ? `${st.post_signal_drawdown.median.toFixed(1)}%`
              : '—'}
          </div>
          <div className="mt-1 text-[11px] text-muted">
            {st.post_signal_drawdown
              ? `最深 ${st.post_signal_drawdown.deepest.toFixed(1)}%（仅已反转）`
              : '暂无已反转信号'}
          </div>
        </div>
      </div>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-xs font-medium text-foreground">指数与利差</h4>
        <div className="flex flex-wrap items-center gap-1">
          {SPREAD_RANGE_OPTIONS.map(([key, label]) => (
            <button
              key={key}
              onClick={() => setRange(key)}
              className={`rounded border px-2 py-0.5 text-[11px] ${
                range === key
                  ? 'border-accent/40 bg-accent/10 text-accent'
                  : 'border-transparent text-muted hover:text-foreground'
              }`}
            >
              {label}
            </button>
          ))}
          <button
            onClick={() => setLogScale((v) => !v)}
            className={`rounded border px-2 py-0.5 text-[11px] ${
              logScale
                ? 'border-accent/40 bg-accent/10 text-accent'
                : 'border-transparent text-muted hover:text-foreground'
            }`}
          >
            对数坐标
          </button>
        </div>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
        <label className="flex items-center gap-1">
          日期标注
          <select
            value={showDateLabels ? 'show' : 'hide'}
            onChange={(e) => setShowDateLabels(e.target.value === 'show')}
            className={selectCls}
            style={{ colorScheme: theme }}
          >
            <option value="show">显示</option>
            <option value="hide">隐藏</option>
          </select>
        </label>
        <label className="flex items-center gap-1">
          隐藏标记
          <select
            value={showMarkers ? 'show' : 'hide'}
            onChange={(e) => setShowMarkers(e.target.value === 'show')}
            className={selectCls}
            style={{ colorScheme: theme }}
          >
            <option value="show">显示</option>
            <option value="hide">隐藏</option>
          </select>
        </label>
        <span className="flex items-center gap-1">
          <span className="inline-block h-0.5 w-4" style={{ background: '#e24b4a' }} />
          盈利收益率利差
        </span>
        <span className="flex items-center gap-1">
          <span
            className="inline-block h-2.5 w-2.5 rounded-full"
            style={{
              background: '#ef4444',
              boxShadow: `0 0 0 1.5px ${theme === 'dark' ? '#f8fafc' : '#0f172a'}`,
            }}
          />
          信号日
        </span>
        <span className="flex items-center gap-1">
          <span
            className="inline-block h-0.5 w-4"
            style={{ background: theme === 'dark' ? '#cbd5e1' : '#334155' }}
          />
          均线
        </span>
        <span className="flex items-center gap-1">
          <span
            className="inline-block w-4 border-t border-dashed"
            style={{ borderColor: '#f59e0b' }}
          />
          上轨（+{d.params.upper_sigma.toFixed(1)}σ）
        </span>
        <span className="flex items-center gap-1">
          <span
            className="inline-block w-4 border-t border-dashed"
            style={{ borderColor: '#3b82f6' }}
          />
          下轨（-{d.params.lower_sigma.toFixed(1)}σ）
        </span>
      </div>
      <div className="mt-2">
        <SpreadChart
          data={d}
          range={range}
          logScale={logScale}
          showDateLabels={showDateLabels}
          showMarkers={showMarkers}
        />
      </div>
      {refreshErrors.length > 0 && (
        <p className="mt-1.5 text-[10px] text-amber-600 dark:text-amber-400">
          上次刷新提示：{refreshErrors.join('; ')}
        </p>
      )}
      <p className="mt-1.5 text-[10px] text-muted">
        全历史 {d.coverage.start} ~ {d.coverage.end} (n={d.coverage.rows}) · 分位 = 当前值在全历史有效样本中的严格小于占比 ·
        到见顶 = 信号日至本轮反转确认日之间利差最高点的交易日数 · 信号后跌幅仅统计已反转信号 · 只呈现统计事实, 不构成方向判断
      </p>
    </section>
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

      {/* ⑤ 股债利差 (沪深300 ERP) — 盈利收益率口径 + 股息率口径, 独立 section */}
      <EquityBondSpreadSection />

      {/* ⑥ 大盘高低点择时 — ERP 分位数 + 宽度/量能复合概率分 + 买卖信号 */}
      <ValuationTimingPanel />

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
