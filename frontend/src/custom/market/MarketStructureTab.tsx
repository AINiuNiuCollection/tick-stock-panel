/**
 * Tab 4 市场结构 (v3-⑤ 宽度; v4 合并情绪周期面板) — 全市场宽度 + 连板梯队情绪。
 *
 * 数据: /api/market/breadth (宽度, 指纹缓存) + /api/market/sentiment (regime_history 薄接线)。
 * 宽度缺失/过期 → 「重新计算」(POST /breadth/rebuild); 情绪未回算 → 引导按钮
 * (POST /api/regime/recompute, 既有端点)。
 * 铁律: 零预测性文字 — 只呈现宽度与情绪事实。
 */
import { useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, Loader2, RefreshCw, TrendingUp } from 'lucide-react'
import { api, type MarketBreadthRow, type MarketRotationRow, type MarketSentimentRow } from '@/lib/api'
import { useTheme } from '@/lib/theme'

const RANGE_OPTIONS = [
  { label: '近250日', days: 250 },
  { label: '近2年', days: 480 },
  { label: '近5年', days: 1200 },
  { label: '全历史', days: 100000 },
]

function fmtPct(v: number | null | undefined): string {
  return v == null ? '—' : `${(v * 100).toFixed(1)}%`
}

function fmtAmount(v: number | null | undefined): string {
  if (v == null) return '—'
  if (v >= 1e12) return `${(v / 1e12).toFixed(2)} 万亿`
  if (v >= 1e8) return `${(v / 1e8).toFixed(0)} 亿`
  return v.toLocaleString('zh-CN')
}

function BreadthChart({ rows, height = 380 }: { rows: MarketBreadthRow[]; height?: number }) {
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  const theme = useTheme()
  useEffect(() => {
    if (!ref.current) return
    if (!chartRef.current) chartRef.current = echarts.init(ref.current)
    const chart = chartRef.current
    const option: echarts.EChartsCoreOption = {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, data: ['站上MA20占比', '创60日新高占比'], textStyle: { color: theme === 'dark' ? '#fff' : '#27272A' } },
      grid: { left: 8, right: 16, top: 26, bottom: 40, containLabel: true },
      xAxis: {
        type: 'category',
        data: rows.map((r) => r.date),
        axisLabel: { formatter: (v: string) => v.slice(0, 7) },
      },
      yAxis: {
        type: 'value',
        min: 0,
        max: 1,
        axisLabel: { formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
        splitLine: { lineStyle: { color: '#eef0f3' } },
      },
      dataZoom: [{ type: 'inside' }, { type: 'slider', bottom: 2, height: 18 }],
      series: [
        {
          name: '站上MA20占比',
          type: 'line',
          data: rows.map((r) => r.pct_above_ma20),
          showSymbol: false,
          lineStyle: { width: 1.3, color: '#f59e0b' },
          itemStyle: { color: '#f59e0b' },
          areaStyle: { opacity: 0.06 },
        },
        {
          name: '创60日新高占比',
          type: 'line',
          data: rows.map((r) => r.pct_new_high_60d),
          showSymbol: false,
          lineStyle: { width: 1.3, color: '#8b5cf6' },
          itemStyle: { color: '#8b5cf6' },
        },
      ],
    }
    chart.setOption(option, { notMerge: true })
  }, [rows, theme])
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

/** 情绪周期面板 — 连板梯队走势图 + 当前快照; 未回算时降级为重算引导。 */
function SentimentPanel() {
  const qc = useQueryClient()
  const theme = useTheme()
  const [recomputing, setRecomputing] = useState(false)
  const q = useQuery({
    queryKey: ['market-sentiment', 250],
    queryFn: () => api.marketSentiment(250),
    staleTime: 5 * 60 * 1000,
    retry: false,
  })
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)
  const rows: MarketSentimentRow[] = q.data?.rows ?? []

  useEffect(() => {
    if (!ref.current || !rows.length) return
    if (!chartRef.current) chartRef.current = echarts.init(ref.current)
    const option: echarts.EChartsCoreOption = {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, data: ['涨停数', '最高连板', '上涨占比'], textStyle: { color: theme === 'dark' ? '#fff' : '#27272A' } },
      grid: { left: 8, right: 8, top: 26, bottom: 40, containLabel: true },
      xAxis: { type: 'category', data: rows.map((r) => r.date), axisLabel: { formatter: (v: string) => v.slice(0, 7) } },
      yAxis: [
        { type: 'value', name: '家/板', splitLine: { lineStyle: { color: '#eef0f3' } } },
        { type: 'value', name: '占比', min: 0, max: 1, axisLabel: { formatter: (v: number) => `${(v * 100).toFixed(0)}%` }, splitLine: { show: false } },
      ],
      dataZoom: [{ type: 'inside' }, { type: 'slider', bottom: 2, height: 18 }],
      series: [
        { name: '涨停数', type: 'bar', data: rows.map((r) => r.limit_up ?? null), itemStyle: { color: '#e24b4a' } },
        { name: '最高连板', type: 'line', data: rows.map((r) => r.max_consecutive ?? null), showSymbol: false, lineStyle: { width: 1.3, color: '#f59e0b' }, itemStyle: { color: '#f59e0b' } },
        { name: '上涨占比', type: 'line', yAxisIndex: 1, data: rows.map((r) => r.up_ratio ?? null), showSymbol: false, lineStyle: { width: 1.3, color: '#8b5cf6' }, itemStyle: { color: '#8b5cf6' } },
      ],
    }
    chartRef.current.setOption(option, { notMerge: true })
  }, [rows, theme])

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

  const recompute = async () => {
    setRecomputing(true)
    try {
      await api.regimeRecompute()
      await qc.invalidateQueries({ queryKey: ['market-sentiment'] })
    } finally {
      setRecomputing(false)
    }
  }

  return (
    <section className="mt-3 rounded-lg border border-border bg-surface p-4">
      <header className="flex items-center justify-between">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <Activity size={15} className="text-accent" />
          情绪周期 · 连板梯队
        </h3>
        <div className="flex items-center gap-2">
          {q.data?.available && q.data.as_of && <span className="text-[10px] text-muted">数据截至 {q.data.as_of}</span>}
          <button
            onClick={recompute}
            disabled={recomputing}
            className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-0.5 text-[11px] text-muted hover:text-foreground disabled:opacity-50"
            title="触发 POST /api/regime/recompute 重算全历史情绪序列 (可能耗时数分钟)"
          >
            {recomputing ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
            {recomputing ? '回算中…' : '重算情绪'}
          </button>
        </div>
      </header>

      {q.isLoading ? (
        <div className="h-[240px] grid place-items-center">
          <Loader2 className="h-5 w-5 animate-spin text-accent" />
        </div>
      ) : !q.data?.available ? (
        <div className="py-8 text-center">
          <p className="text-xs text-muted">情绪序列未回算 — 连板梯队/涨跌家数需要 regime 全历史批算</p>
          <button
            onClick={recompute}
            disabled={recomputing}
            className="mt-3 inline-flex items-center gap-1.5 rounded-md border border-accent px-3 py-1.5 text-sm text-accent hover:bg-accent hover:text-white disabled:opacity-50"
          >
            {recomputing ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
            {recomputing ? '回算中… (可能耗时数分钟)' : '立即回算 (全历史)'}
          </button>
        </div>
      ) : (
        <>
          <div ref={ref} style={{ height: 260, width: '100%' }} />
          {q.data.current && (
            <div className="mt-2 grid grid-cols-2 md:grid-cols-4 xl:grid-cols-8 gap-x-6 gap-y-1 text-xs">
              <KV k="阶段" v={q.data.current.phase_label ?? q.data.current.phase ?? '—'} />
              <KV k="涨停" v={q.data.current.limit_up != null ? String(q.data.current.limit_up) : '—'} tone="up" />
              <KV k="跌停" v={q.data.current.limit_down != null ? String(q.data.current.limit_down) : '—'} tone="down" />
              <KV k="炸板" v={q.data.current.broken_limit != null ? String(q.data.current.broken_limit) : '—'} />
              <KV k="最高连板" v={q.data.current.max_consecutive != null ? String(q.data.current.max_consecutive) : '—'} />
              <KV k="首板" v={q.data.current.first_board != null ? String(q.data.current.first_board) : '—'} />
              <KV k="晋级率" v={q.data.current.promo_rate != null ? `${(q.data.current.promo_rate * 100).toFixed(0)}%` : '—'} />
              <KV k="封板率" v={q.data.current.seal_rate != null ? `${(q.data.current.seal_rate * 100).toFixed(0)}%` : '—'} />
            </div>
          )}
          <p className="mt-2 text-xs text-muted">
            情绪 = 连板梯队口径 (regime 全历史批算); 阶段划分阈值按 2020-08~2026-08 分位标定。
          </p>
        </>
      )}
    </section>
  )
}

/** 轮动面板 — 概念/行业涨幅排名矩阵 → 新晋 / 持续强势 / 退潮三栏。 */
function RotationPanel() {
  const [days, setDays] = useState(12)
  const [kind, setKind] = useState<'concept' | 'industry'>('concept')
  const q = useQuery({
    queryKey: ['market-rotation', days, kind],
    queryFn: () => api.marketRotation({ days, kind, top_n: 10, drop_threshold: 30 }),
    staleTime: 5 * 60 * 1000,
    retry: false,
  })
  const d = q.data

  const Column = ({ title, rows, tone }: { title: string; rows: MarketRotationRow[]; tone: string }) => (
    <div className="rounded-md border border-border/60 p-2">
      <h4 className={`text-xs font-medium ${tone}`}>{title}</h4>
      {rows.length ? (
        <ul className="mt-1.5 space-y-1">
          {rows.map((r) => (
            <li key={r.member} className="flex items-center justify-between gap-2 text-xs">
              <span className="truncate text-foreground" title={r.member}>
                {r.member}
              </span>
              <span className="flex shrink-0 items-center gap-1.5 font-mono">
                <span className={r.pct != null && r.pct >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}>
                  {r.pct == null ? '—' : `${r.pct >= 0 ? '+' : ''}${r.pct.toFixed(1)}%`}
                </span>
                <span className="text-[10px] text-muted">#{r.rank_now ?? '—'}</span>
              </span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-2 text-xs text-muted">—</p>
      )}
    </div>
  )

  return (
    <section className="mt-3 rounded-lg border border-border bg-surface p-4">
      <header className="flex items-center justify-between">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <TrendingUp size={15} className="text-accent" />
          轮动研究 · 概念/行业排名矩阵
        </h3>
        <div className="flex items-center gap-2 text-xs">
          <select
            value={kind}
            onChange={(e) => setKind(e.target.value as 'concept' | 'industry')}
            className="rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground"
          >
            <option value="concept">概念</option>
            <option value="industry">行业</option>
          </select>
          <select
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
            className="rounded-md border border-border bg-base px-2 py-1 text-xs text-foreground"
          >
            {[7, 12, 20, 30].map((v) => (
              <option key={v} value={v}>
                近{v}日
              </option>
            ))}
          </select>
          {d?.as_of && <span className="text-[10px] text-muted">截至 {d.as_of}</span>}
          {q.isFetching && <Loader2 className="h-3 w-3 animate-spin text-accent" />}
        </div>
      </header>
      {q.isError ? (
        <p className="mt-3 text-xs text-muted">
          轮动矩阵加载失败 ({q.error instanceof Error ? q.error.message : '未知错误'})
        </p>
      ) : d?.available ? (
        <>
          <div className="mt-3 grid grid-cols-1 md:grid-cols-3 gap-2">
            <Column title="▲ 新晋 (5日前排名 30 开外)" rows={d.rising} tone="text-red-600 dark:text-red-400" />
            <Column title="■ 持续强势 (全窗口平均排名前列)" rows={d.persistent} tone="text-foreground" />
            <Column title="▼ 退潮 (5日前 Top 跌出 30)" rows={d.fading} tone="text-green-600 dark:text-green-400" />
          </div>
          <p className="mt-2 text-[10px] text-muted">
            口径: 个股涨幅按概念/行业成分聚合排名 ({d.kind_count} 个{kind === 'concept' ? '概念' : '行业'}) ·
            对照日 {d.past_ref} · 涨幅 = 窗口累计
          </p>
        </>
      ) : (
        <p className="mt-3 text-xs text-muted">轮动矩阵暂无数据</p>
      )}
    </section>
  )
}

export function MarketStructureTab() {
  const qc = useQueryClient()
  const [days, setDays] = useState(250)
  const [rebuilding, setRebuilding] = useState(false)
  const q = useQuery({
    queryKey: ['market-breadth', days],
    queryFn: () => api.marketBreadth(days),
    staleTime: 5 * 60 * 1000,
    retry: false,
  })

  const rebuild = async () => {
    setRebuilding(true)
    try {
      await api.marketBreadthRebuild()
      await qc.invalidateQueries({ queryKey: ['market-breadth'] })
    } finally {
      setRebuilding(false)
    }
  }

  if (q.isLoading) {
    return (
      <div className="h-full grid place-items-center">
        <Loader2 className="h-6 w-6 animate-spin text-accent" />
      </div>
    )
  }
  if (q.isError) {
    // 404 = 未计算/过期; 其他错误直接透出
    return (
      <div className="h-full grid place-items-center px-8">
        <div className="text-center max-w-md">
          <p className="text-sm text-secondary">
            宽度序列未就绪 ({q.error instanceof Error ? q.error.message : '未知错误'})
          </p>
          <button
            onClick={rebuild}
            disabled={rebuilding}
            className="mt-3 inline-flex items-center gap-1.5 rounded-md border border-accent px-3 py-1.5 text-sm text-accent hover:bg-accent hover:text-white disabled:opacity-50"
          >
            {rebuilding ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
            {rebuilding ? '全历史扫描中…' : '重新计算 (全历史)'}
          </button>
        </div>
      </div>
    )
  }
  const data = q.data
  if (!data) return null
  const last = data.rows[data.rows.length - 1]

  return (
    <div className="h-full overflow-y-auto p-5">
      {/* 范围切换 + 重建 */}
      <div className="mb-3 flex items-center justify-between">
        <div className="flex gap-1">
          {RANGE_OPTIONS.map((o) => (
            <button
              key={o.days}
              onClick={() => setDays(o.days)}
              className={`rounded-md px-2.5 py-1 text-xs transition-colors ${
                days === o.days ? 'bg-accent text-white' : 'border border-border text-muted hover:text-foreground'
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>
        <button
          onClick={rebuild}
          disabled={rebuilding}
          className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-muted hover:text-foreground disabled:opacity-50"
          title="enriched 分区更新后全量重算宽度序列"
        >
          {rebuilding ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          {rebuilding ? '扫描中…' : '重算'}
        </button>
      </div>

      {/* 宽度走势图 */}
      <section className="rounded-lg border border-border bg-surface p-4">
        <header className="flex items-center justify-between">
          <h3 className="text-sm font-medium text-foreground">全市场宽度走势</h3>
          <span className="text-[10px] text-muted">
            样本 = 沪深北全市场个股 ({last?.sample_count} 只) · 数据截至 {data.as_of}
          </span>
        </header>
        <div className="mt-2">
          <BreadthChart rows={data.rows} />
        </div>
      </section>

      {/* 当前快照 */}
      <section className="mt-3 rounded-lg border border-border bg-surface p-4">
        <h3 className="text-sm font-medium text-foreground">当前结构快照 · {data.as_of}</h3>
        {last && (
          <div className="mt-3 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-x-8 gap-y-1.5 text-sm">
            <KV k="站上 MA20 占比" v={fmtPct(last.pct_above_ma20)} tone={last.pct_above_ma20 >= 0.5 ? 'up' : 'down'} />
            <KV k="创 60 日新高占比" v={fmtPct(last.pct_new_high_60d)} />
            <KV k="全市场成交额" v={fmtAmount(last.total_amount)} />
            <KV
              k="成交额 250 日分位"
              v={last.amount_pctile_250 == null ? '—' : fmtPct(last.amount_pctile_250)}
              tone={last.amount_level === 'extreme_high' ? 'up' : last.amount_level === 'extreme_low' ? 'down' : undefined}
            />
          </div>
        )}
        <p className="mt-2 text-xs text-muted">
          宽度 = 全市场个股口径 (不含指数); 序列共 {data.total_days} 个交易日, 缓存指纹随 enriched 分区更新自动过期。
        </p>
      </section>

      {/* 情绪周期 (v4 合并) — 连板梯队走势 + 当前快照, 未回算时降级引导 */}
      <SentimentPanel />

      {/* 轮动研究 (v4) — 概念/行业排名矩阵三栏 */}
      <RotationPanel />
    </div>
  )
}
