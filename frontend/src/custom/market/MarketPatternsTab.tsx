/**
 * Tab 5 历史规律 (v4) — "同类历史情形 N 次, 之后怎么走, 现在何处"。
 *
 * 复刻 dapanyanjiu.jpg 的统计叙事范式: 全历史指数K线 + 形态事件时点标记 +
 * 事后 T+5/20/60 分布卡片 + 无条件基准对照 + 当前位置。
 * 统计纪律: ①独立事件聚类 (N 日内重复触发只算一次) ②条件分布旁必列基准率。
 * 铁律: 零预测性文字 — 只呈现统计事实, 不下结论。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { useQuery } from '@tanstack/react-query'
import { History, Loader2, Search } from 'lucide-react'
import {
  api,
  type MarketPatternDef,
  type MarketPatternDist,
  type MarketPatternStatsResponse,
} from '@/lib/api'
import { CORE_INDEX_OPTIONS } from './MarketOverviewTab'
import { useTheme } from '@/lib/theme'

/** 事件后归一化路径窗口 (与后端 fwd_windows 的 60 对齐) */
const FAN_WINDOW = 60
const EVENT_COLOR = '#c0392b'

function Chart({
  data,
  height = 380,
}: {
  data: MarketPatternStatsResponse
  height?: number
}) {
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  const theme = useTheme()

  useEffect(() => {
    if (!ref.current) return
    if (!chartRef.current) chartRef.current = echarts.init(ref.current)
    const { dates, closes } = data.series
    const dateIdx = new Map(dates.map((d, i) => [d, i]))
    const marks = data.events
      .map((e) => {
        const idx = dateIdx.get(e.date)
        if (idx == null) return null
        return {
          coord: [idx, closes[idx] * 0.985],
          symbol: 'triangle',
          symbolSize: 9,
          itemStyle: { color: EVENT_COLOR },
          label: { show: false },
        }
      })
      .filter((p): p is NonNullable<typeof p> => p !== null)
    const option: echarts.EChartsCoreOption = {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, data: ['收盘'], textStyle: { color: theme === 'dark' ? '#fff' : '#27272A' } },
      grid: { left: 8, right: 16, top: 26, bottom: 40, containLabel: true },
      xAxis: { type: 'category', data: dates, axisLabel: { formatter: (v: string) => v.slice(0, 4) } },
      yAxis: { type: 'value', scale: true, splitLine: { lineStyle: { color: '#eef0f3' } } },
      dataZoom: [
        // 默认聚焦近 250 日, 避免 26 年全历史挤压; 滑块可回看全历史
        ...(dates.length > 250
          ? [{ type: 'inside' as const, start: (1 - 250 / dates.length) * 100, end: 100 }]
          : [{ type: 'inside' as const }]),
        { type: 'slider', bottom: 2, height: 18 },
      ],
      series: [
        {
          name: '收盘',
          type: 'line',
          data: closes,
          showSymbol: false,
          lineStyle: { width: 1.2, color: '#3b82f6' },
          itemStyle: { color: '#3b82f6' },
          markPoint: { data: marks as any[], animation: false },
        },
      ],
    }
    chartRef.current.setOption(option, { notMerge: true })
  }, [data, theme])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !ref.current) return
    let ro: ResizeObserver | undefined
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => chart.resize())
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

/** 扇形归一化路径 — 每个事件后 FAN_WINDOW 日收盘 rebased 100, 半透明叠加。 */
function FanChart({ data, height = 300 }: { data: MarketPatternStatsResponse; height?: number }) {
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  const theme = useTheme()

  const paths = useMemo(() => {
    const { dates, closes } = data.series
    const dateIdx = new Map(dates.map((d, i) => [d, i]))
    return data.events
      .map((e) => {
        const start = dateIdx.get(e.date)
        if (start == null || !closes[start]) return null
        const end = Math.min(start + FAN_WINDOW + 1, closes.length)
        const base = closes[start]
        return {
          date: e.date,
          points: closes.slice(start, end).map((c) => +((c / base) * 100).toFixed(2)),
        }
      })
      .filter((p): p is NonNullable<typeof p> => p !== null)
  }, [data])

  useEffect(() => {
    if (!ref.current || !paths.length) return
    if (!chartRef.current) chartRef.current = echarts.init(ref.current)
    const x = Array.from({ length: FAN_WINDOW + 1 }, (_, i) => `T+${i}`)
    const series: echarts.EChartsCoreOption[] = paths.map((p) => ({
      name: p.date,
      type: 'line',
      data: p.points,
      showSymbol: false,
      lineStyle: { width: 1, opacity: 0.35, color: '#3b82f6' },
      itemStyle: { color: '#3b82f6' },
      emphasis: { lineStyle: { width: 2, opacity: 1 } },
      tooltip: { valueFormatter: (v: number) => `${v.toFixed(1)} (${((v / 100 - 1) * 100).toFixed(1)}%)` },
    }))
    const option: echarts.EChartsCoreOption = {
      tooltip: { trigger: 'item' },
      legend: { show: false },
      grid: { left: 8, right: 16, top: 14, bottom: 24, containLabel: true },
      xAxis: { type: 'category', data: x },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: { formatter: (v: number) => `${v.toFixed(0)}` },
        splitLine: { lineStyle: { color: theme === 'dark' ? '#333' : '#eef0f3' } },
      },
      series: [
        ...series,
        {
          name: '基准100',
          type: 'line',
          data: x.map(() => 100),
          showSymbol: false,
          silent: true,
          lineStyle: { width: 1, type: 'dashed', color: '#94a3b8' },
          itemStyle: { color: '#94a3b8' },
        },
      ],
    }
    chartRef.current.setOption(option, { notMerge: true })
  }, [paths, theme])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !ref.current) return
    let ro: ResizeObserver | undefined
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => chart.resize())
      ro.observe(ref.current)
    }
    return () => {
      ro?.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])

  if (!paths.length) return null
  return (
    <section className="rounded-lg border border-border bg-surface p-4">
      <header className="flex items-center justify-between">
        <h3 className="text-sm font-medium text-foreground">事件后 T+{FAN_WINDOW} 归一化路径</h3>
        <span className="text-[10px] text-muted">事件日 = 100 · 共 {paths.length} 条 · hover 单条看明细</span>
      </header>
      <div ref={ref} style={{ height, width: '100%' }} className="mt-2" />
    </section>
  )
}

function fmtDist(v: number | undefined, suffix = '%'): string {
  return v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}${suffix}`
}

function fmtDistInt(v: number | undefined): string {
  return v == null ? '—' : String(v)
}

/** 分布卡片 — 条件分布 vs 无条件基准并排 (基准率对照铁律)。 */
function DistCards({ data }: { data: MarketPatternStatsResponse }) {
  return (
    <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
      {data.fwd_windows.map((w) => {
        const s: MarketPatternDist = data.stats[String(w)] ?? { n: 0 }
        const b: MarketPatternDist = data.baseline[String(w)] ?? { n: 0 }
        const noEdge = s.n > 0 && b.n > 0 && (s.win_rate ?? 0) - (b.win_rate ?? 0) < 0.02
        return (
          <section key={w} className="rounded-lg border border-border bg-surface p-4">
            <h4 className="text-sm font-medium text-foreground">T+{w} 事后收益</h4>
            <table className="mt-2 w-full text-xs">
              <thead>
                <tr className="border-b border-border text-muted">
                  <th className="py-1 text-left font-medium">口径</th>
                  <th className="py-1 text-right font-medium">样本</th>
                  <th className="py-1 text-right font-medium">中位数</th>
                  <th className="py-1 text-right font-medium">均值</th>
                  <th className="py-1 text-right font-medium">胜率</th>
                  <th className="py-1 text-right font-medium">最差</th>
                  <th className="py-1 text-right font-medium">最好</th>
                </tr>
              </thead>
              <tbody>
                <tr className="border-b border-border/40">
                  <td className="py-1.5 text-foreground">形态事件</td>
                  <td className="py-1.5 text-right font-mono text-foreground">{fmtDistInt(s.n)}</td>
                  <td className={`py-1.5 text-right font-mono ${(s.median ?? 0) >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>{fmtDist(s.median)}</td>
                  <td className={`py-1.5 text-right font-mono ${(s.mean ?? 0) >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>{fmtDist(s.mean)}</td>
                  <td className="py-1.5 text-right font-mono text-foreground">{s.win_rate == null ? '—' : `${(s.win_rate * 100).toFixed(1)}%`}</td>
                  <td className="py-1.5 text-right font-mono text-green-600 dark:text-green-400">{fmtDist(s.min)}</td>
                  <td className="py-1.5 text-right font-mono text-red-600 dark:text-red-400">{fmtDist(s.max)}</td>
                </tr>
                <tr>
                  <td className="py-1.5 text-muted">无条件基准</td>
                  <td className="py-1.5 text-right font-mono text-muted">{fmtDistInt(b.n)}</td>
                  <td className="py-1.5 text-right font-mono text-muted">{fmtDist(b.median)}</td>
                  <td className="py-1.5 text-right font-mono text-muted">{fmtDist(b.mean)}</td>
                  <td className="py-1.5 text-right font-mono text-muted">{b.win_rate == null ? '—' : `${(b.win_rate * 100).toFixed(1)}%`}</td>
                  <td className="py-1.5 text-right font-mono text-muted">{fmtDist(b.min)}</td>
                  <td className="py-1.5 text-right font-mono text-muted">{fmtDist(b.max)}</td>
                </tr>
              </tbody>
            </table>
            {s.n > 0 && noEdge && (
              <p className="mt-1.5 text-[10px] text-muted">
                事件胜率与基准基本持平 — 该窗口下形态无统计边际, 如实并列供对照
              </p>
            )}
          </section>
        )
      })}
    </div>
  )
}

type PatternQueryArgs = Parameters<typeof api.marketPatternStats>[0]

export function MarketPatternsTab() {
  const theme = useTheme()
  const [symbol, setSymbol] = useState('000001.SH')
  const [patternId, setPatternId] = useState('extreme_low_volume')
  const [threshold, setThreshold] = useState('0.10')
  const [crashPct, setCrashPct] = useState('3')
  const [requireVolumeSpike, setRequireVolumeSpike] = useState(false)
  const [minDays, setMinDays] = useState('20')
  const [clusterGap, setClusterGap] = useState('5')
  const [applied, setApplied] = useState<PatternQueryArgs | null>(null)

  const patternsQ = useQuery({
    queryKey: ['market-patterns'],
    queryFn: () => api.marketPatterns(),
    staleTime: 60 * 60 * 1000,
  })
  const patterns: MarketPatternDef[] = patternsQ.data?.patterns ?? []
  const pattern = patterns.find((p) => p.id === patternId)

  const queryArgs = {
    index_symbol: symbol,
    pattern: patternId,
    ...(patternId === 'extreme_low_volume' ? { threshold: Number(threshold) } : {}),
    ...(patternId === 'crash_day'
      ? { crash_pct: Number(crashPct), require_volume_spike: requireVolumeSpike }
      : {}),
    ...(patternId === 'prolonged_weakness' || patternId === 'down_streak' ? { min_days: Number(minDays) } : {}),
    cluster_gap: Number(clusterGap),
  }

  const statsQ = useQuery({
    queryKey: ['market-pattern-stats', applied],
    queryFn: () => api.marketPatternStats(applied!),
    enabled: applied != null,
    staleTime: 5 * 60 * 1000,
    retry: false,
  })

  useEffect(() => {
    // 首次注册表就绪后自动执行默认查询
    if (!applied && patterns.length) setApplied(queryArgs)
  }, [patterns]) // eslint-disable-line react-hooks/exhaustive-deps

  // 切换形态时用该形态的默认参数刷新输入框
  useEffect(() => {
    if (!pattern) return
    if (pattern.params.threshold != null) setThreshold(String(pattern.params.threshold))
    if (pattern.params.crash_pct != null) setCrashPct(String(pattern.params.crash_pct))
    if (pattern.params.min_days != null) setMinDays(String(pattern.params.min_days))
  }, [patternId, pattern])

  const inputCls =
    'rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground w-20'
  const labelCls = 'text-xs text-muted'
  /** 回车即触发统计 — 免去鼠标找按钮 */
  const enterSubmit = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') setApplied(queryArgs)
  }

  const data = statsQ.data

  return (
    <div className="h-full overflow-y-auto p-5">
      {/* 参数区 */}
      <section className="rounded-lg border border-border bg-surface p-4">
        <header className="flex items-center justify-between">
          <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
            <History size={15} className="text-accent" />
            历史规律 · 形态事件统计
          </h3>
          <span className="text-[10px] text-muted">
            纪律: 同形态 {clusterGap} 个交易日内重复触发只算一次事件 · 条件分布旁列无条件基准
          </span>
        </header>
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <span className={labelCls}>指数</span>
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
          <span className={labelCls}>形态</span>
          <select
            value={patternId}
            onChange={(e) => setPatternId(e.target.value)}
            className="rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground"
            style={{ colorScheme: theme }}
          >
            {patterns.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
              </option>
            ))}
          </select>
          {patternId === 'extreme_low_volume' && (
            <label className="flex items-center gap-1.5">
              <span className={labelCls}>缩量分位阈值</span>
              <input className={inputCls} value={threshold} onChange={(e) => setThreshold(e.target.value)} onKeyDown={enterSubmit} />
            </label>
          )}
          {patternId === 'crash_day' && (
            <>
              <label className="flex items-center gap-1.5">
                <span className={labelCls}>单日跌幅(%)≥</span>
                <input className={inputCls} value={crashPct} onChange={(e) => setCrashPct(e.target.value)} onKeyDown={enterSubmit} />
              </label>
              <label className="flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={requireVolumeSpike}
                  onChange={(e) => setRequireVolumeSpike(e.target.checked)}
                />
                <span className={labelCls}>需伴极端放量 (区分恐慌抛售)</span>
              </label>
            </>
          )}
          {(patternId === 'prolonged_weakness' || patternId === 'down_streak') && (
            <label className="flex items-center gap-1.5">
              <span className={labelCls}>最少天数</span>
              <input className={inputCls} value={minDays} onChange={(e) => setMinDays(e.target.value)} onKeyDown={enterSubmit} />
            </label>
          )}
          <label className="flex items-center gap-1.5">
            <span className={labelCls}>事件聚类间隔(交易日)</span>
            <input className={inputCls} value={clusterGap} onChange={(e) => setClusterGap(e.target.value)} onKeyDown={enterSubmit} />
          </label>
          <button
            onClick={() => setApplied(queryArgs)}
            disabled={statsQ.isFetching}
            className="inline-flex items-center gap-1.5 rounded-md bg-accent px-3 py-1.5 text-xs text-white hover:opacity-90 disabled:opacity-50"
          >
            {statsQ.isFetching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Search className="h-3.5 w-3.5" />}
            统计
          </button>
          {statsQ.isFetching && <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />}
        </div>
      </section>

      {/* 结果区 */}
      {statsQ.isError ? (
        <div className="mt-3 rounded-lg border border-border bg-surface p-8 text-center text-sm text-red-600 dark:text-red-400">
          统计失败 ({statsQ.error instanceof Error ? statsQ.error.message : '未知错误'}) — 请确认指数有本地日K数据
        </div>
      ) : data ? (
        <div className="mt-3 flex flex-col gap-3">
          {/* 主图: 全历史 + 事件标记 */}
          <section className="rounded-lg border border-border bg-surface p-4">
            <header className="flex items-center justify-between">
              <h3 className="text-sm font-medium text-foreground">
                {data.label} · 历史事件标记 ({data.events.length} 次)
              </h3>
              <span className="text-[10px] text-muted">
                {data.current.active
                  ? `当前处于事件中 · 距最近事件 ${data.current.trading_days_since_last_event} 个交易日`
                  : data.current.last_event_date
                    ? `最近一次事件 ${data.current.last_event_date} · 已过 ${data.current.trading_days_since_last_event} 个交易日`
                    : '历史无事件'}
              </span>
            </header>
            <div className="mt-2">
              <Chart data={data} />
            </div>
          </section>

          {/* 分布卡片: 条件 vs 基准 */}
          <DistCards data={data} />

          {/* 扇形归一化路径 */}
          <FanChart data={data} />

          {/* 事件明细表 */}
          <section className="rounded-lg border border-border bg-surface p-4">
            <h3 className="text-sm font-medium text-foreground">事件明细</h3>
            <div className="mt-2 max-h-64 overflow-y-auto">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-surface">
                  <tr className="border-b border-border text-muted">
                    <th className="px-2 py-1.5 text-left font-medium">事件日</th>
                    <th className="px-2 py-1.5 text-right font-medium">收盘</th>
                    {data.fwd_windows.map((w) => (
                      <th key={w} className="px-2 py-1.5 text-right font-medium">T+{w}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {[...data.events].reverse().map((e) => (
                    <tr key={e.date} className="border-b border-border/40 hover:bg-base/60">
                      <td className="px-2 py-1.5 font-mono text-foreground">{e.date}</td>
                      <td className="px-2 py-1.5 text-right font-mono">{e.close}</td>
                      {data.fwd_windows.map((w) => {
                        const v = e[String(w)] as number | null
                        return (
                          <td
                            key={w}
                            className={`px-2 py-1.5 text-right font-mono ${
                              v == null ? 'text-muted' : v >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'
                            }`}
                          >
                            {v == null ? '—' : fmtDist(v, '')}
                          </td>
                        )
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      ) : (
        <div className="mt-3 h-[200px] grid place-items-center">
          <Loader2 className="h-6 w-6 animate-spin text-accent" />
        </div>
      )}
    </div>
  )
}
