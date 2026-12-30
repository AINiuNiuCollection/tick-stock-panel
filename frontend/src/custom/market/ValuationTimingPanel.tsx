/**
 * 大盘高低点择时面板 (valuation timing) — ERP 分位数 + 宽度/量能复合概率分。
 *
 * 与股债利差 section 的分工:
 *   利差 section 回答"利差在绝对坐标系的历史位置" (描述);
 *   本面板回答"当前处于底部区/顶部区的概率分、买卖信号、历史同分数前瞻胜率"
 *   (概率化前瞻, 交易决策导向)。
 *
 * 铁律: 分数≠买卖建议 — 每个数字旁都给出样本量与置信区间, 判断留给交易员;
 *       walk-forward 分段表诚实展示"分数高不保证立刻反转"的历史证据。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { useQuery } from '@tanstack/react-query'
import { Crosshair, HelpCircle, Loader2, Settings2 } from 'lucide-react'
import { api, type ValuationTimingQuery, type ValuationTimingSignal } from '@/lib/api'
import { useTheme } from '@/lib/theme'

const DN_COLOR = '#1d9e75'

function scoreTone(score: number, threshold: number): string {
  if (score >= threshold) return 'text-red-600 dark:text-red-400'
  if (score >= threshold - 10) return 'text-amber-600 dark:text-amber-400'
  return 'text-foreground'
}

/** 分数仪表: 大数字 + 阈值刻度条 */
function ScoreGauge({
  label,
  score,
  threshold,
  tone,
}: {
  label: string
  score: number | null
  threshold: number
  tone: string
}) {
  const pct = score == null ? 0 : Math.min(100, Math.max(0, score))
  return (
    <div className="rounded-lg border border-border bg-base p-3">
      <div className="flex items-baseline justify-between">
        <span className="text-xs text-secondary">{label}</span>
        {score != null && score >= threshold && (
          <span className="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400">
            信号区
          </span>
        )}
      </div>
      <div className={`mt-1 font-mono text-3xl font-semibold ${tone}`}>
        {score == null ? '—' : score.toFixed(1)}
      </div>
      <div className="relative mt-2 h-1.5 rounded-full bg-border/60">
        <div
          className={`absolute inset-y-0 left-0 rounded-full ${tone.replace('text-', 'bg-')}`}
          style={{ width: `${pct}%` }}
        />
        <div
          className="absolute -top-0.5 h-2.5 w-0.5 bg-foreground/70"
          style={{ left: `${threshold}%` }}
          title={`阈值 ${threshold}`}
        />
      </div>
      <div className="mt-1 flex justify-between text-[10px] text-muted">
        <span>0</span>
        <span>阈值 {threshold}</span>
        <span>100</span>
      </div>
    </div>
  )
}

/** 复合分历史单调性图: 分数桶 vs 250日胜率/平均收益 (预测力的核心证据) */
function BucketChart({
  buckets,
}: {
  buckets: Record<string, { n_days: number; [k: string]: unknown }>
}) {
  const theme = useTheme()
  const ref = useRef<HTMLDivElement>(null)
  const chartRef = useRef<echarts.ECharts | null>(null)

  const { labels, wins, means, counts } = useMemo(() => {
    const labels: string[] = []
    const wins: number[] = []
    const means: number[] = []
    const counts: number[] = []
    for (const [k, v] of Object.entries(buckets)) {
      const h = v['250'] as { n?: number; win_rate?: number; mean_ret_pct?: number } | undefined
      if (!h || !h.n) continue
      labels.push(k)
      wins.push((h.win_rate ?? 0) * 100)
      means.push(h.mean_ret_pct ?? 0)
      counts.push(h.n)
    }
    return { labels, wins, means, counts }
  }, [buckets])

  useEffect(() => {
    if (!ref.current) return
    if (!chartRef.current) {
      chartRef.current = echarts.init(ref.current)
    }
    const grid = theme === 'dark' ? '#374151' : '#e5e7eb'
    const label = theme === 'dark' ? '#9ca3af' : '#6b7280'
    chartRef.current.setOption({
      grid: { left: 42, right: 42, top: 28, bottom: 24 },
      tooltip: {
        trigger: 'axis',
        formatter: (params: unknown) => {
          const ps = params as { dataIndex?: number }[]
          const i = ps[0]?.dataIndex
          if (i == null) return ''
          return `${labels[i]} 分<br/>胜率 ${wins[i].toFixed(0)}% · 均值 ${means[i].toFixed(1)}% · ${counts[i]} 个交易日`
        },
      },
      xAxis: { type: 'category', data: labels, axisLabel: { color: label, fontSize: 10 }, axisLine: { lineStyle: { color: grid } } },
      yAxis: [
        { type: 'value', max: 100, axisLabel: { color: label, formatter: '{value}%' }, splitLine: { lineStyle: { color: grid, opacity: 0.4 } } },
        { type: 'value', axisLabel: { color: label, formatter: '{value}%' }, splitLine: { show: false } },
      ],
      series: [
        {
          type: 'bar',
          name: '胜率',
          data: wins,
          yAxisIndex: 0,
          itemStyle: { color: (p: { dataIndex: number }) => (labels[p.dataIndex] ? (wins[p.dataIndex] >= 55 ? DN_COLOR : grid) : grid), borderRadius: [3, 3, 0, 0] },
          barWidth: '55%',
        },
        {
          type: 'line',
          name: '平均收益',
          data: means,
          yAxisIndex: 1,
          symbol: 'circle',
          symbolSize: 6,
          lineStyle: { width: 2, color: '#f59e0b' },
          itemStyle: { color: '#f59e0b' },
        },
      ],
    })
  }, [labels, wins, means, counts, theme])

  useEffect(() => {
    const onResize = () => chartRef.current?.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chartRef.current?.dispose()
      chartRef.current = null
    }
  }, [])

  return <div ref={ref} style={{ height: 200 }} />
}

function SignalTable({ signals, threshold }: { signals: ValuationTimingSignal[]; threshold: number }) {
  const sorted = [...signals].sort((a, b) => (a.date < b.date ? 1 : -1))
  return (
    <div className="max-h-64 overflow-y-auto rounded-md border border-border/60">
      <table className="w-full text-xs">
        <thead className="sticky top-0 bg-base">
          <tr className="text-left text-muted">
            <th className="px-2 py-1.5 font-medium">日期</th>
            <th className="px-2 py-1.5 font-medium">方向</th>
            <th className="px-2 py-1.5 font-medium">分数</th>
            <th className="px-2 py-1.5 font-medium">60日</th>
            <th className="px-2 py-1.5 font-medium">120日</th>
            <th className="px-2 py-1.5 font-medium">250日</th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((s) => {
            const f250 = s.fwd['250']
            const f120 = s.fwd['120']
            const f60 = s.fwd['60']
            const ret = f250?.ret_pct
            return (
              <tr key={`${s.date}-${s.direction}`} className="border-t border-border/40">
                <td className="px-2 py-1.5 font-mono">{s.date}</td>
                <td className="px-2 py-1.5">
                  {s.direction === 'bottom' ? (
                    <span className="text-green-600 dark:text-green-400">底部</span>
                  ) : (
                    <span className="text-red-600 dark:text-red-400">顶部</span>
                  )}
                  {s.strong && (
                    <span
                      className="ml-1 rounded bg-accent/15 px-1 py-0.5 text-[9px] font-medium text-accent"
                      title={`强信号档: ERP 分位 ${(s.erp_pct != null ? s.erp_pct * 100 : 0).toFixed(0)}% 到位`}
                    >
                      强
                    </span>
                  )}
                </td>
                <td className={`px-2 py-1.5 font-mono ${scoreTone(s.score, threshold)}`}>{s.score.toFixed(1)}</td>
                {!f250?.ret_pct && f250 ? (
                  <td colSpan={3} className="px-2 py-1.5 text-muted">
                    周期未走完
                  </td>
                ) : (
                  <>
                    <td className={`px-2 py-1.5 font-mono ${(f60?.ret_pct ?? 0) >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>
                      {f60?.ret_pct != null ? `${f60.ret_pct >= 0 ? '+' : ''}${f60.ret_pct}%` : '—'}
                    </td>
                    <td className={`px-2 py-1.5 font-mono ${(f120?.ret_pct ?? 0) >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>
                      {f120?.ret_pct != null ? `${f120.ret_pct >= 0 ? '+' : ''}${f120.ret_pct}%` : '—'}
                    </td>
                    <td className={`px-2 py-1.5 font-mono font-medium ${ret != null && ret >= 0 ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'}`}>
                      {ret != null ? `${ret >= 0 ? '+' : ''}${ret}%` : '—'}
                    </td>
                  </>
                )}
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function ValuationTimingPanel() {
  const [query, setQuery] = useState<ValuationTimingQuery>({})
  const [debounced, setDebounced] = useState<ValuationTimingQuery>({})
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [helpOpen, setHelpOpen] = useState(false)

  useEffect(() => {
    const t = window.setTimeout(() => setDebounced(query), 300)
    return () => window.clearTimeout(t)
  }, [query])

  const q = useQuery({
    queryKey: ['market-valuation-timing', debounced],
    queryFn: () => api.marketValuationTiming(debounced),
    staleTime: 5 * 60 * 1000,
    retry: false,
    placeholderData: (prev) => prev,
  })

  const d = q.data
  const p = d?.params
  const cur = d?.current
  const bottom250 = d?.signal_stats.bottom['250']
  const top250 = d?.signal_stats.top['250']
  const bottomStrong250 = d?.strong_stats.bottom['250']
  const topStrong250 = d?.strong_stats.top['250']

  const statLine = (
    s: { n?: number; win_rate?: number; win_ci95?: [number, number]; mean_ret_pct?: number } | undefined,
    prefix: string,
  ) => {
    if (!s || !s.n) return `${prefix}: 样本不足`
    const lo = s.win_ci95 ? (s.win_ci95[0] * 100).toFixed(0) : '—'
    const hi = s.win_ci95 ? (s.win_ci95[1] * 100).toFixed(0) : '—'
    return `${prefix}: 胜率 ${(s.win_rate! * 100).toFixed(0)}% (95%CI ${lo}~${hi}%) · 均值 ${s.mean_ret_pct! >= 0 ? '+' : ''}${s.mean_ret_pct!.toFixed(1)}% · n=${s.n}`
  }

  return (
    <section className="rounded-lg border border-border bg-surface p-4">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="flex items-center gap-1.5 text-sm font-medium text-foreground">
          <Crosshair size={15} className="text-accent" />
          大盘高低点择时 · 概率分
        </h3>
        <div className="flex items-center gap-2">
          {d && <span className="text-[10px] text-muted">数据截至 {d.as_of}</span>}
          <button
            type="button"
            aria-pressed={helpOpen}
            onClick={() => setHelpOpen((v) => !v)}
            className={`inline-flex h-7 w-7 items-center justify-center rounded border transition-colors ${
              helpOpen ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border bg-base text-secondary hover:text-foreground'
            }`}
            title="查看概率分说明"
          >
            <HelpCircle className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            aria-pressed={settingsOpen}
            onClick={() => setSettingsOpen((v) => !v)}
            className={`inline-flex h-7 w-7 items-center justify-center rounded border transition-colors ${
              settingsOpen ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border bg-base text-secondary hover:text-foreground'
            }`}
            title="参数设置"
          >
            <Settings2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </header>

      {helpOpen && (
        <div className="mt-3 rounded-md border border-border bg-base p-3 text-[11px] leading-relaxed text-secondary">
          <div className="mb-1.5 font-medium text-foreground">概率分口径</div>
          <div className="grid grid-cols-1 gap-x-6 gap-y-1.5 md:grid-cols-2">
            <div>
              <b className="text-foreground">底部分</b>：ERP {p?.pctile_years}年滚动分位 ×{p?.w_erp} + 宽度恐慌
              (1−宽度分位) ×{p?.w_breadth} + 量能分位 ×{p?.w_amount}。分数上穿 {p?.bottom_threshold} 触发底部信号，回落至{' '}
              {p?.rearm_level} 以下重新武装。ERP 中枢跨期漂移 (2005-2010 中位 1.1% → 2024-2026 中位 5.9%)，固定阈值失效，故全部改用相对分位。
            </div>
            <div>
              <b className="text-foreground">顶部分</b>：ERP 低分位 + 宽度亢奋 (高分位) 加权。历史实测: 底部分 10-19 → 250日胜率
              14%，90-99 → 84%，单调性是该体系有效性的核心证据 (见下方柱状图)。
            </div>
            <div>
              <b className="text-foreground">前瞻统计</b>：信号时刻输出未来 60/120/250 日收益分布与胜率95%置信区间
              (独立信号计数, 非重叠天数) — 区别于利差 section 的事后反转统计。
              <b className="text-foreground">强信号档</b>：复合分达标且 ERP 分位到位 (底部≥{p?.strong_erp_level != null ? (p.strong_erp_level * 100).toFixed(0) : 70}% / 顶部≤{p?.strong_erp_level != null ? ((1 - p.strong_erp_level) * 100).toFixed(0) : 30}%) —
              弱 ERP 触发的复合信号 (如 2021-07 erp 分位仅 51%) 历史上显著拉低整体胜率, 强档单独统计供分层决策。
            </div>
            <div>
              <b className="text-foreground">walk-forward</b>：按 2 年切段检验各时段信号胜率 —
              分段表会诚实展示弱势时段 (如 2011、2021 段 0% 胜率)，分数高≠立刻反转，仓位决策需结合样本量自行判断。
            </div>
          </div>
        </div>
      )}

      {settingsOpen && p && (
        <div className="mt-3 flex flex-wrap items-end gap-3 rounded-md border border-border bg-base p-3">
          {(
            [
              ['pctile_years', '分位窗口(年)', 1, 10, 0.5],
              ['bottom_threshold', '底部阈值', 50, 95, 5],
              ['top_threshold', '顶部阈值', 50, 95, 5],
              ['rearm_level', '重武装水位', 0, 90, 5],
            ] as const
          ).map(([key, label, min, max, step]) => (
            <label key={key} className="flex flex-col gap-1 text-[10px] text-muted">
              {label}
              <input
                type="number"
                min={min}
                max={max}
                step={step}
                value={query[key] ?? (p[key as keyof typeof p] as number)}
                onChange={(e) =>
                  setQuery((prev) => ({ ...prev, [key]: e.target.value === '' ? undefined : Number(e.target.value) }))
                }
                className="w-20 rounded border border-border bg-surface px-2 py-1 font-mono text-xs text-foreground"
              />
            </label>
          ))}
          <span className="text-[10px] text-muted">
            权重 (ERP×{p.w_erp} + 宽度×{p.w_breadth} + 量能×{p.w_amount}) 由后端固定, 改权重需调 API Query
          </span>
        </div>
      )}

      {q.isLoading && (
        <div className="mt-6 flex items-center justify-center gap-2 text-muted">
          <Loader2 className="h-4 w-4 animate-spin" /> 概率分计算中…
        </div>
      )}
      {q.isError && (
        <p className="mt-4 text-xs text-muted">
          择时数据不可用 — 需先生成股债利差数据 (POST /api/market/equity_bond_spread/refresh) 并确保宽度序列存在。
        </p>
      )}

      {d && cur && p && (
        <>
          {/* ① 状态卡: 底部分 / 顶部分 仪表 + 三因子分解 */}
          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
            <ScoreGauge
              label="底部分 (便宜+恐慌+放量)"
              score={cur.bottom_score}
              threshold={p.bottom_threshold}
              tone={scoreTone(cur.bottom_score, p.bottom_threshold)}
            />
            <ScoreGauge
              label="顶部分 (贵+亢奋)"
              score={cur.top_score}
              threshold={p.top_threshold}
              tone={scoreTone(cur.top_score, p.top_threshold)}
            />
            <div className="rounded-lg border border-border bg-base p-3">
              <div className="text-xs text-secondary">因子分解 · {cur.date}</div>
              <dl className="mt-2 space-y-1.5 text-xs">
                <div className="flex justify-between">
                  <dt className="text-muted">ERP 10Y</dt>
                  <dd className="font-mono text-foreground">
                    {cur.erp.toFixed(2)}% · {cur.erp_pct != null ? `${(cur.erp_pct * 100).toFixed(0)}分位` : '—'}
                  </dd>
                </div>
                <div className="flex justify-between">
                  <dt className="text-muted">宽度 (MA20 上方占比)</dt>
                  <dd className="font-mono text-foreground">
                    {cur.breadth_pct != null ? `${(cur.breadth_pct * 100).toFixed(0)}分位` : '—'}
                  </dd>
                </div>
                <div className="flex justify-between">
                  <dt className="text-muted">量能分位</dt>
                  <dd className="font-mono text-foreground">
                    {cur.amount_pct != null ? `${(cur.amount_pct * 100).toFixed(0)}` : '—'}
                  </dd>
                </div>
                <div className="flex justify-between">
                  <dt className="text-muted">沪深300</dt>
                  <dd className="font-mono text-foreground">{cur.hs300_close?.toFixed(2) ?? '—'}</dd>
                </div>
              </dl>
              {!cur.breadth_available && <p className="mt-2 text-[10px] text-amber-600">宽度数据缺失, 概率分降级为 ERP 单因子</p>}
            </div>
          </div>

          {/* ② 历史同分数单调性 + 信号汇总 */}
          <div className="mt-3 grid grid-cols-1 gap-3 xl:grid-cols-2">
            <div className="rounded-lg border border-border bg-base p-3">
              <div className="mb-1 text-xs font-medium text-foreground">底部分数 → 历史 250 日胜率/收益</div>
              <p className="mb-1 text-[10px] text-muted">分数越高历史上前瞻胜率越高 (单调性 = 预测力证据); 灰柱 = 胜率 &lt; 55%</p>
              <BucketChart buckets={d.score_buckets.bottom} />
            </div>
            <div className="flex flex-col gap-2">
              <div className="rounded-md border border-border bg-base p-3 text-xs">
                <div className="mb-1.5 font-medium text-foreground">信号前瞻汇总 (250 日)</div>
                <p className="font-mono text-[11px] text-secondary">{statLine(bottom250, '底部信号')}</p>
                <p className="mt-1 font-mono text-[11px] text-secondary">{statLine(top250, '顶部信号')}</p>
                <div className="mt-1.5 border-t border-border/40 pt-1.5" title={`强信号 = 复合分达标且 ERP 分位到位 (底部 ≥${p ? (p.strong_erp_level * 100).toFixed(0) : 70}% / 顶部 ≤${p ? ((1 - p.strong_erp_level) * 100).toFixed(0) : 30}%) — 弱 ERP 触发的信号历史上显著拉低胜率`}>
                  <p className="font-mono text-[11px] text-accent">{statLine(bottomStrong250, '底部·强信号')}</p>
                  <p className="mt-1 font-mono text-[11px] text-accent">{statLine(topStrong250, '顶部·强信号')}</p>
                </div>
              </div>
              <div className="flex-1">
                <div className="mb-1 flex items-center justify-between text-xs">
                  <span className="font-medium text-foreground">
                    信号明细 ({d.bottom_signals.length + d.top_signals.length})
                  </span>
                  <span className="text-[10px] text-muted">红=顶部 绿=底部 · 涨跌幅为信号后指数收益</span>
                </div>
                <SignalTable
                  signals={[...d.bottom_signals, ...d.top_signals]}
                  threshold={Math.min(p.bottom_threshold, p.top_threshold)}
                />
              </div>
            </div>
          </div>

          {/* ③ walk-forward 稳定性 (诚实展示弱势时段) */}
          <div className="mt-3 rounded-md border border-border bg-base p-3">
            <div className="mb-1.5 text-xs font-medium text-foreground">
              walk-forward 分段稳定性 (2 年/段) — 分数高 ≠ 立刻反转
            </div>
            <div className="flex flex-wrap gap-1.5">
              {d.walk_forward.map((seg) => (
                <span
                  key={seg.start}
                  title={`${seg.start} ~ ${seg.end}: ${seg.signals} 个底部信号, 250日胜率 ${
                    seg.win_rate_250d != null ? `${(seg.win_rate_250d * 100).toFixed(0)}%` : '—'
                  }, 均值 ${seg.mean_ret_250d != null ? `${seg.mean_ret_250d}%` : '—'}`}
                  className={`rounded px-2 py-1 font-mono text-[10px] ${
                    seg.signals === 0
                      ? 'bg-border/40 text-muted'
                      : (seg.win_rate_250d ?? 0) >= 0.5
                        ? 'bg-green-500/10 text-green-700 dark:text-green-400'
                        : 'bg-red-500/10 text-red-700 dark:text-red-400'
                  }`}
                >
                  {seg.start.slice(0, 4)}-{seg.end.slice(0, 4)} {seg.signals}↑
                  {seg.win_rate_250d != null ? ` ${(seg.win_rate_250d * 100).toFixed(0)}%` : ''}
                </span>
              ))}
            </div>
          </div>
        </>
      )}
    </section>
  )
}
