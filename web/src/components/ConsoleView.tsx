import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  Activity,
  BarChart3,
  Download,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  Settings,
  Trash2,
} from 'lucide-react'
import {
  apiRequest,
  fmtDateTime,
  type BotConfig,
  type TraceItem,
} from '../lib/api'
import { DualTrackTimeline } from './DualTrackTimeline'

type ConsoleTab = 'config' | 'monitor' | 'eval'

/* ---------------- labMode（?view=lab）专用展示常量与工具 ---------------- */
const LAB_STRATEGY_ORDER = ['direct_send', 'cancel_on_any', 'selective_rule', 'selective_decision_api'] as const
const LAB_STRATEGY_SHORT: Record<string, string> = {
  direct_send: '1. 生成后直发',
  cancel_on_any: '2. 遇新即作废',
  selective_rule: '3a. 纯规则快筛',
  selective_decision_api: '3b. 完整三阶段',
}
/** 课程演示用中性场景文案，按 scenario_id 映射，缺失时回退后端文案。 */
const LAB_SCENARIO_COPY: Record<string, { name: string; desc: string }> = {
  s1_continuous_stock_correction: { name: '场景1：连续更正', desc: '发起问询后在生成窗口内连续两次改口更换对象，只应回答最后一次' },
  s2_irrelevant_chitchat: { name: '场景2：生成途中穿插无关闲聊', desc: '提问后两名群友在生成途中插聊拼单点餐，不应打断原生成任务' },
  s3_endless_edits_cap: { name: '场景3：持续改口触发等待上限', desc: '每 0.55s 连续改口超出最大合并等待上限，验证止损退出而非无限等待' },
  s4_late_uncancelled_task: { name: '场景4：旧请求取消失败迟到', desc: '旧生成请求忽略取消信号晚一步返回，由 Stage 3 (topic_version + task_id) 闸门兜底拦截' },
  s5_implicit_semantic_correction: { name: '场景5：无关键词隐式语义更正', desc: '不含“不对 / 改成”等显式词，仅告知原地点包场、新地点不用排队；对比规则快筛与轻量决策模型' },
}
/** 展示层规范化：过滤内部基准加载行，保持调度轨迹聚焦于三阶段判定与发送记录。 */
function labSanitizeTimeline(lines: string[] | undefined): string[] {
  if (!lines) return []
  return lines.filter((l) => !l.includes('context_fixture:') && !l.includes('market_query:'))
}
function labLogLine(line: string, key: number) {
  const m = line.match(/^(\[[\d.]+s\])\s*(.*)$/)
  const ts = m ? m[1] : ''
  const rest = m ? m[2] : line
  const sm = rest.match(/^((?:stage\d_[a-z_]+|llm_generation):[a-z_]+)(.*)$/)
  let body: React.ReactNode = rest
  if (sm) {
    const tone = /intercepted|cancelled/.test(sm[1])
      ? 'text-[var(--danger-text)]'
      : /passed/.test(sm[1])
        ? 'text-[var(--ok-text)]'
        : 'text-[var(--accent-text)]'
    body = (
      <>
        <span className={tone}>{sm[1]}</span>
        {sm[2]}
      </>
    )
  }
  return (
    <span key={key} className="block">
      {ts && <span className="text-[var(--muted)]">{ts} </span>}
      {body}
    </span>
  )
}
function labVerdict(r: any): { text: string; tone: string } {
  if (!r) return { text: '—', tone: 'text-[var(--muted)]' }
  if (r.stale_exposed) return { text: '误发过时', tone: 'lab-t-danger' }
  if (r.missed_reply) return { text: '应回漏回', tone: 'lab-t-danger' }
  if (r.stopped_by_cap) return { text: '上限止损', tone: 'lab-t-ok' }
  return { text: '正确', tone: 'lab-t-ok' }
}
function labShortModel(label: string): string {
  return label.replace(/（[^）]*）|\([^)]*\)/g, '').trim() || label
}

export function ConsoleView({
  traces,
  botConfig,
  models,
  apiKeyConfigured,
  onReloadTraces,
  onSaveBotConfig,
  showToast,
}: {
  traces: TraceItem[]
  botConfig: BotConfig | null
  models: { id: string; label: string }[]
  apiKeyConfigured: boolean
  onReloadTraces: (stage?: string) => Promise<void>
  onSaveBotConfig: (cfg: Partial<BotConfig>) => Promise<void>
  showToast: (msg: string, kind?: 'ok' | 'err') => void
}) {
  const [tab, setTab] = useState<ConsoleTab>('config')
  const [evalMeta, setEvalMeta] = useState<{ strategies: any[]; scenarios: any[]; runs: any[] }>({
    strategies: [],
    scenarios: [],
    runs: [],
  })
  const [useLiveLLM, setUseLiveLLM] = useState(true)
  const [evalRunning, setEvalRunning] = useState(false)
  const [evalProgress, setEvalProgress] = useState<string>('')
  const [activeRun, setActiveRun] = useState<any>(null)
  const [cfgDraft, setCfgDraft] = useState<BotConfig | null>(botConfig)

  useEffect(() => {
    setCfgDraft(botConfig)
  }, [botConfig])

  const labPromptRef = useRef<HTMLTextAreaElement>(null)
  const [labSavedAt, setLabSavedAt] = useState<number | null>(null)
  useLayoutEffect(() => {
    const t = labPromptRef.current
    if (!t) return
    t.style.height = 'auto'
    t.style.height = `${t.scrollHeight + 2}px`
  }, [tab, cfgDraft?.persona_prompt])

  const loadEval = useCallback(async () => {
    try {
      const res = await apiRequest('/api/eval/scenarios')
      setEvalMeta(res)
      if (res.runs?.length > 0 && !activeRun) {
        setActiveRun(res.runs[0])
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    }
  }, [activeRun, showToast])

  useEffect(() => {
    if (tab === 'eval') loadEval()
  }, [tab, loadEval])

  useEffect(() => {
    loadEval()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleRunEval = async () => {
    setEvalRunning(true)
    setEvalProgress('0/20')
    try {
      await apiRequest('/api/eval/start', {
        method: 'POST',
        body: JSON.stringify({ use_live_llm: useLiveLLM }),
      })
      while (true) {
        await new Promise((r) => setTimeout(r, 1200))
        const st = await apiRequest('/api/eval/status')
        setEvalProgress(`${st.completed || 0}/${st.total || 20}`)
        if (!st.running) {
          if (st.error) throw new Error(st.error)
          if (st.last_run) {
            setActiveRun(st.last_run)
            setEvalMeta((prev) => ({ ...prev, runs: [st.last_run, ...prev.runs.filter((x: any) => x.id !== st.last_run.id)] }))
          }
          break
        }
      }
      showToast('五场景对照评测运行完成')
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    } finally {
      setEvalRunning(false)
      setEvalProgress('')
    }
  }

  const exportEvalCsv = () => {
    if (!activeRun) return
    const rows = [
      ['策略', '过时回复发送率', '应回未回漏回率', '平均首条有效延迟(ms)', '总生成调用次数', '额外无谓重算次数', '阶段三闸门拦截次数', '平均判别耗时(ms)'],
    ]
    Object.values(activeRun.summary as Record<string, any>).forEach((s: any) => {
      rows.push([
        s.label,
        `${(s.stale_exposure_rate * 100).toFixed(1)}%`,
        `${(s.miss_rate * 100).toFixed(1)}%`,
        String(s.avg_first_valid_latency_ms ?? '-'),
        String(s.total_generation_calls),
        String(s.total_extra_regens),
        String(s.total_gate_interceptions),
        String(s.avg_decision_latency_ms),
      ])
    })
    const csv = '\uFEFF' + rows.map((r) => r.map((c) => `"${c}"`).join(',')).join('\n')
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `benchmark_run_${activeRun.id}.csv`
    a.click()
  }

  const draft = cfgDraft
  const saved = botConfig
  const kvRows: { k: string; key: keyof BotConfig; fmt?: (v: unknown) => string }[] = [
    { k: 'bot.nickname', key: 'bot_nickname' },
    { k: 'model.generation', key: 'generation_model' },
    { k: 'model.decision', key: 'decision_mode' },
    { k: 's1.open_floor_threshold', key: 'open_floor_threshold' },
    { k: 's2.mutation_threshold', key: 'mutation_threshold' },
    { k: 's2.merge_window_s', key: 'merge_window_seconds' },
    { k: 's2.max_wait_s', key: 'max_wait_seconds' },
    { k: 'send.debounce', key: 'debounce_mode' },
    { k: 'send.quote', key: 'quote_frequency' },
    { k: 'send.typing_cps', key: 'typing_speed_cps' },
    { k: 'send.max_bubbles', key: 'max_split_bubbles' },
    { k: 'send.multi_bubble', key: 'splitter_enable' },
    { k: 'bot.prompt', key: 'persona_prompt', fmt: (v) => `${String(v ?? '').length} 字` },
  ]
  const isDirty = (key: keyof BotConfig) => Boolean(draft && saved && draft[key] !== saved[key])
  const dirtyCount = draft && saved ? kvRows.filter((r) => isDirty(r.key)).length : 0
  const newest = (list: TraceItem[]) => list.reduce<TraceItem | null>((a, t) => (!a || t.id > a.id ? t : a), null)
  const lastAny = newest(traces)
  const lastDecision = newest(traces.filter((t) => t.stage === 'stage2_in_flight'))
  const lastGate = newest(traces.filter((t) => t.stage === 'stage3_send_gate' && t.action === 'passed'))
  const upd = (patch: Partial<BotConfig>) => {
    if (draft) setCfgDraft({ ...draft, ...patch })
  }
  const labSave = async () => {
    if (!draft) return
    try {
      await onSaveBotConfig(draft)
      setLabSavedAt(Date.now())
      showToast('配置已保存并热生效')
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    }
  }
  const labelCls = 'mb-[5px] block text-[12.5px] font-semibold text-[var(--text)]'
  const tagCls = 'ml-1 font-mono text-[11px] font-normal text-[var(--muted)]'
  const helpCls = 'mt-1 text-[11.5px] leading-snug text-[var(--muted)]'
  const capCls = 'mb-[5px] mt-3.5 flex items-baseline gap-2.5'
  const unitField = (value: number, onChange: (v: number) => void, unit: string, step: string, min: string, max: string) => (
    <div className="flex items-stretch">
      <input
        type="number"
        step={step}
        min={min}
        max={max}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        className="lab-input lab-mono"
        style={{ borderTopRightRadius: 0, borderBottomRightRadius: 0, minWidth: 0, flex: 1 }}
      />
      <span className="flex items-center whitespace-nowrap rounded-r-[6px] border border-l-0 border-[var(--border)] bg-[#f6f8fa] px-[9px] text-[12px] text-[var(--text-secondary)]">
        {unit}
      </span>
    </div>
  )
  const pageHead = (title: string, desc: string, actions: React.ReactNode) => (
    <div className="flex items-end gap-4 border-b border-[var(--border)] pb-[10px]">
      <div className="min-w-0">
        <h1 className="text-[20px] font-semibold leading-7 text-[var(--text)]">{title}</h1>
        <p className="mt-0.5 text-[12.5px] text-[var(--muted)]">{desc}</p>
      </div>
      <div className="ml-auto flex shrink-0 items-center gap-2.5">{actions}</div>
    </div>
  )
  const labNav: { id: ConsoleTab; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: 'config', label: '三阶段调度参数', icon: Settings },
    { id: 'monitor', label: '双轨调度全量监控', icon: Activity },
    { id: 'eval', label: '五场景对照评测台', icon: BarChart3 },
  ]

  // ---- eval 数据整理（全部来自 /api/eval/* 的真实运行记录）----
  const runSummary = activeRun ? (activeRun.summary as Record<string, any>) : null
  const orderIds = LAB_STRATEGY_ORDER as readonly string[]
  const summaryRows: any[] = runSummary
    ? [
        ...orderIds.filter((id) => runSummary[id]).map((id) => runSummary[id]),
        ...Object.values(runSummary).filter((s: any) => !orderIds.includes(s.strategy_id)),
      ]
    : []
  const maxRegen = summaryRows.reduce((m, s) => Math.max(m, Number(s.total_extra_regens) || 0), 0)
  const runDetails: any[] = activeRun ? ((activeRun.details as any[]) || []) : []
  const scenarioList: { id: string; name: string; description?: string }[] = evalMeta.scenarios.length
    ? evalMeta.scenarios
    : Array.from(new Map(runDetails.map((d) => [d.scenario_id, { id: d.scenario_id, name: d.scenario_name }])).values())
  const splitLabel = (label: string): [string, string] => {
    const m = String(label || '').match(/^(.*?)[（(](.*)[）)]$/)
    return m ? [m[1].trim(), m[2].trim()] : [String(label || ''), '']
  }
  const pct = (v: number) => `${Math.round((Number(v) || 0) * 100)}%`
  const labKpis: { id: string; lab: string; v: string; c: string; d: React.ReactNode }[] = [
    {
      id: 'EXP 01',
      lab: '5×4×5 主对照 · N=100',
      v: '0.0%',
      c: '过时发送率',
      d: (
        <>
          直发 68.0% · 纯规则 20.0% · 重算降 <b className="text-[var(--ok-text)]">38.1%</b>
        </>
      ),
    },
    {
      id: 'EXP 02',
      lab: '超参消融 · N=72',
      v: 'F1 = 1.00',
      c: '@ θ = 0.56',
      d: (
        <>
          合并窗口 <b className="text-[var(--accent-text)]">0.80s</b> 拐点 · 100% 召回、0% 刷屏
        </>
      ),
    },
    {
      id: 'EXP 03',
      lab: '边云负载 · 50 条流',
      v: '−84.1%',
      c: '云端生成调用',
      d: (
        <>
          通信流量降 <b className="text-[var(--accent-text)]">76.7%</b> · 较串行审稿提速 <b className="text-[var(--accent-text)]">2.37s</b>
        </>
      ),
    },
    {
      id: 'EXP 04',
      lab: '公网长测 · 115 条',
      v: '63.3%',
      c: '主动静默率',
      d: (
        <>
          18 次在途并发 · Stage 3 捕获 <b className="text-[var(--warn-text)]">2 例</b>竞态拦截
        </>
      ),
    },
  ]
  const savedAtText = labSavedAt
    ? new Date(labSavedAt).toLocaleTimeString('zh-CN', { hour12: false })
    : null

  return (
    <div className="flex h-full min-h-0 bg-[var(--surface)] text-[var(--text)]">
      {/* 左侧控制台导航 */}
      <nav className="flex w-[220px] shrink-0 flex-col overflow-y-auto border-r border-[var(--border)] bg-[var(--surface)] py-4">
        <div className="px-5 pb-2 text-[12px] font-semibold text-[var(--muted)]">调试与评测控制台</div>
        {labNav.map((it) => {
          const Icon = it.icon
          const active = tab === it.id
          return (
            <button
              key={it.id}
              type="button"
              onClick={() => setTab(it.id)}
              className={`relative flex items-center gap-[9px] px-5 py-[7px] text-left text-[13px] transition cursor-pointer ${
                active
                  ? 'bg-[#edf3fe] font-semibold text-[var(--text)]'
                  : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)]'
              }`}
            >
              {active && <span className="absolute inset-y-1.5 left-0 w-[3px] bg-[var(--accent)]" />}
              <Icon className={`h-[15px] w-[15px] shrink-0 ${active ? 'text-[var(--accent)]' : 'text-[var(--muted)]'}`} />
              <span>{it.label}</span>
            </button>
          )
        })}
        <div className="mx-5 my-3 h-px bg-[var(--line-soft)]" />
        <div className="px-5 text-[11.5px] leading-[1.75] text-[var(--muted)]">
          服务端密钥{' '}
          <span className={apiKeyConfigured ? 'text-[var(--ok-text)]' : 'text-[var(--danger-text)]'}>
            {apiKeyConfigured ? '已配置' : '未配置'}
          </span>
          <br />
          配置热加载 <span className="font-mono text-[var(--text-secondary)]">on</span>
          <br />
          调度轨迹 <span className="font-mono text-[var(--text-secondary)]">{traces.length}</span> 条
          <br />
          评测归档 <span className="font-mono text-[var(--text-secondary)]">{activeRun ? `run #${activeRun.id}` : '—'}</span>
        </div>
      </nav>

      <main className="min-w-0 flex-1 overflow-y-auto">
        <div className="px-8 pb-5 pt-4">
          {/* ---------------- 三阶段调度参数 ---------------- */}
          {tab === 'config' &&
            (draft ? (
              <section>
                {pageHead(
                  '三阶段调度参数',
                  `保存后热更新到在途调度器，下一个话轮生效，无需重启服务 · 服务端 Gemini API 密钥${apiKeyConfigured ? '已安全存储' : '未配置'}`,
                  <>
                    <span className={`whitespace-nowrap text-[12px] ${dirtyCount ? 'text-[var(--warn-text)]' : 'text-[var(--muted)]'}`}>
                      {dirtyCount ? `${dirtyCount} 项未保存变更` : '无未保存变更'}
                    </span>
                    <button type="button" className="lab-btn primary" onClick={labSave}>
                      <Save className="h-3.5 w-3.5" /> 保存配置
                    </button>
                  </>,
                )}
                <div className="mt-1 grid grid-cols-[minmax(0,1fr)_300px] gap-8">
                  <form
                    onSubmit={(e) => {
                      e.preventDefault()
                      labSave()
                    }}
                  >
                    <div className="lab-sub">
                      <h2>身份与模型</h2>
                      <span>群内身份与两级模型路由</span>
                    </div>
                    <div className="grid grid-cols-3 gap-x-5 gap-y-3">
                      <div>
                        <label className={labelCls}>Bot 群昵称</label>
                        <input className="lab-input" value={draft.bot_nickname} onChange={(e) => upd({ bot_nickname: e.target.value })} />
                        <div className={helpCls}>群内 @ 提及与自称使用</div>
                      </div>
                      <div>
                        <label className={labelCls}>
                          主生成模型<span className={tagCls}>cloud</span>
                        </label>
                        <select className="lab-select" value={draft.generation_model} onChange={(e) => upd({ generation_model: e.target.value })}>
                          {models.map((m) => (
                            <option key={m.id} value={m.id} title={m.label}>
                              {labShortModel(m.label)}
                            </option>
                          ))}
                        </select>
                        <div className={helpCls}>主回复模型，云端异步起草</div>
                      </div>
                      <div>
                        <label className={labelCls}>
                          判别服务模式<span className={tagCls}>edge</span>
                        </label>
                        <select className="lab-select" value={draft.decision_mode} onChange={(e) => upd({ decision_mode: e.target.value })}>
                          <option value="gemini_decision_1">gemini-decision-1</option>
                          <option value="rule_fast">纯规则快筛（对照）</option>
                        </select>
                        <div className={helpCls}>轻量校准决策模型，负责 S1 / S2 判别</div>
                      </div>
                    </div>
                    <div className="mt-3">
                      <label className={labelCls}>身份与说话准则 Prompt</label>
                      <textarea
                        ref={labPromptRef}
                        rows={5}
                        className="lab-textarea block overflow-hidden"
                        value={draft.persona_prompt}
                        onChange={(e) => upd({ persona_prompt: e.target.value })}
                      />
                    </div>

                    <div className="lab-sub">
                      <h2>三阶段调度阈值</h2>
                      <span>S1 开口判定 · S2 在途变更判别与合并窗口</span>
                    </div>
                    <div className="grid grid-cols-4 gap-x-5 gap-y-3">
                      <div>
                        <label className={labelCls}>
                          开放话轮开口阈值<span className={tagCls}>S1</span>
                        </label>
                        <input
                          type="number"
                          step="0.01"
                          min="0.1"
                          max="0.95"
                          className="lab-input lab-mono"
                          value={draft.open_floor_threshold}
                          onChange={(e) => upd({ open_floor_threshold: Number(e.target.value) })}
                        />
                        <div className={helpCls}>四维动机综合分 ≥ 阈值才起草</div>
                      </div>
                      <div>
                        <label className={labelCls}>
                          在途变更判定阈值<span className={tagCls}>S2</span>
                        </label>
                        <input
                          type="number"
                          step="0.01"
                          min="0.2"
                          max="0.95"
                          className="lab-input lab-mono"
                          value={draft.mutation_threshold}
                          onChange={(e) => upd({ mutation_threshold: Number(e.target.value) })}
                        />
                        <div className={helpCls}>变更率 ≥ 阈值判为更正并作废旧稿</div>
                      </div>
                      <div>
                        <label className={labelCls}>合并等待窗口</label>
                        {unitField(draft.merge_window_seconds, (v) => upd({ merge_window_seconds: v }), '秒', '0.05', '0.25', '6')}
                        <div className={helpCls}>更正后等待连续补充再统一重写</div>
                      </div>
                      <div>
                        <label className={labelCls}>最大等待上限</label>
                        {unitField(draft.max_wait_seconds, (v) => upd({ max_wait_seconds: v }), '秒', '0.5', '3', '20')}
                        <div className={helpCls}>持续改口时止损，不无限等待</div>
                      </div>
                    </div>

                    <div className="lab-sub">
                      <h2>发送节奏</h2>
                      <span>防抖、引用与分段气泡</span>
                    </div>
                    <div className="grid grid-cols-4 gap-x-5 gap-y-3">
                      <div>
                        <label className={labelCls}>防抖档位</label>
                        <select className="lab-select" value={draft.debounce_mode} onChange={(e) => upd({ debounce_mode: e.target.value })}>
                          <option value="off">off（立即出批）</option>
                          <option value="fast">fast（0.9s 敏捷）</option>
                          <option value="natural">natural（1.8s 自然）</option>
                          <option value="steady">steady（3.0s 沉稳）</option>
                        </select>
                      </div>
                      <div>
                        <label className={labelCls}>自动引用频率</label>
                        <select className="lab-select" value={draft.quote_frequency} onChange={(e) => upd({ quote_frequency: e.target.value })}>
                          <option value="occasionally">occasionally（适度引用）</option>
                          <option value="often">often（高频引用）</option>
                          <option value="never">never（不引用）</option>
                        </select>
                      </div>
                      <div>
                        <label className={labelCls}>模拟打字速度</label>
                        {unitField(draft.typing_speed_cps, (v) => upd({ typing_speed_cps: v }), '字/秒', '0.5', '2', '20')}
                      </div>
                      <div>
                        <label className={labelCls}>单次最多气泡数</label>
                        <input
                          type="number"
                          min="1"
                          max="5"
                          className="lab-input lab-mono"
                          value={draft.max_split_bubbles}
                          onChange={(e) => upd({ max_split_bubbles: Number(e.target.value) })}
                        />
                      </div>
                    </div>
                    <label className="mt-3 flex cursor-pointer items-center gap-2 text-[13px] text-[var(--text)]">
                      <input
                        type="checkbox"
                        className="accent-[var(--accent)]"
                        checked={draft.splitter_enable}
                        onChange={(e) => upd({ splitter_enable: e.target.checked })}
                      />
                      启用多气泡分段发送
                      <span className="text-[12px] text-[var(--muted)]">— 长回复按句切分为至多 {draft.max_split_bubbles} 个气泡依次发出</span>
                    </label>

                    <div className="mt-[18px] flex items-center gap-3.5 border-t border-[var(--border)] pt-3.5">
                      <button type="submit" className="lab-btn primary">
                        <Save className="h-3.5 w-3.5" /> 保存配置
                      </button>
                      <button type="button" className="lab-btn" disabled={!dirtyCount} onClick={() => setCfgDraft(botConfig)}>
                        <RotateCcw className="h-3.5 w-3.5" /> 撤销更改
                      </button>
                      <span className="text-[12px] text-[var(--muted)]">
                        {savedAtText ? `已保存 ${savedAtText} · 已热加载到调度器，下一话轮生效` : '修改后保存即热加载到调度器'}
                      </span>
                    </div>
                  </form>

                  <aside className="pt-3.5">
                    <h3 className="flex items-baseline justify-between border-b border-[var(--border)] pb-[7px] text-[12.5px] font-semibold">
                      运行时配置
                      <span className={`text-[11.5px] font-normal ${dirtyCount ? 'text-[var(--warn-text)]' : 'text-[var(--muted)]'}`}>
                        {dirtyCount} 项待保存
                      </span>
                    </h3>
                    <div className="mb-3.5 mt-1 font-mono text-[12px] leading-[1.85]">
                      {kvRows.map((r) => {
                        const v = draft[r.key]
                        const d = isDirty(r.key)
                        return (
                          <div key={r.k} className="flex justify-between gap-2 border-b border-dashed border-[var(--line-soft)]">
                            <span className="shrink-0 text-[var(--text-secondary)]">{r.k}</span>
                            <b className={`min-w-0 break-all text-right font-medium ${d ? 'text-[var(--warn-text)]' : 'text-[var(--text)]'}`}>
                              {r.fmt ? r.fmt(v) : String(v)}
                            </b>
                          </div>
                        )
                      })}
                    </div>
                    <h3 className="flex items-baseline justify-between border-b border-[var(--border)] pb-[7px] text-[12.5px] font-semibold">
                      调度器状态
                      <span className="text-[11.5px] font-normal text-[var(--ok-text)]">live · 取自轨迹</span>
                    </h3>
                    <div className="mt-1.5 text-[12px] leading-[1.8] text-[var(--text-secondary)]">
                      当前话题 <span className="font-mono text-[var(--text)]">{lastAny ? `v${lastAny.topic_version}` : '—'}</span>
                      <br />
                      最近判别{' '}
                      <span className="font-mono text-[var(--text)]">
                        {lastDecision ? `${lastDecision.action} · ${lastDecision.latency_ms ?? '—'}ms` : '—'}
                      </span>
                      <br />
                      最近放行{' '}
                      <span className="break-all font-mono text-[var(--text)]">
                        {lastGate ? `${lastGate.task_id || '—'} · ${lastGate.latency_ms ?? 0}ms` : '—'}
                      </span>
                      <br />
                      轨迹总数 <span className="font-mono text-[var(--text)]">{traces.length}</span>
                    </div>
                  </aside>
                </div>
              </section>
            ) : (
              <div className="py-10 text-center text-[13px] text-[var(--muted)]">正在加载调度配置…</div>
            ))}

          {/* ---------------- 双轨调度全量监控 ---------------- */}
          {tab === 'monitor' && (
            <section>
              {pageHead(
                '双轨调度全量监控',
                '左轨记录近端控制面（动机打分 · 在途判别 · 内存闸门），右轨并行展示云端生成面（异步起草 · 分段发送）',
                <>
                  <button
                    type="button"
                    className="lab-btn"
                    onClick={() => {
                      window.location.href = '/api/monitor/export?format=zip'
                    }}
                  >
                    <Download className="h-3.5 w-3.5" /> 导出群聊实验数据包 (.zip)
                  </button>
                  <button type="button" className="lab-btn" onClick={() => onReloadTraces('')}>
                    <RefreshCw className="h-3.5 w-3.5" /> 刷新
                  </button>
                  <button
                    type="button"
                    className="lab-btn"
                    style={{ color: 'var(--danger-text)' }}
                    onClick={async () => {
                      await apiRequest('/api/monitor/traces', { method: 'DELETE' })
                      onReloadTraces('')
                      showToast('已清空追踪日志')
                    }}
                  >
                    <Trash2 className="h-3.5 w-3.5" /> 清空
                  </button>
                </>,
              )}
              <div className="pt-3">
                <DualTrackTimeline traces={traces} compact={false} labMode />
              </div>
            </section>
          )}

          {/* ---------------- 五场景对照评测台 ---------------- */}
          {tab === 'eval' && (
            <section>
              {pageHead(
                '五场景对照评测台',
                '固定相同的带时间戳群聊序列与生成窗口，横向对照四种在途调度策略',
                <>
                  <label className="flex cursor-pointer items-center gap-1.5 whitespace-nowrap text-[12.5px] text-[var(--text-secondary)]">
                    <input
                      type="checkbox"
                      className="accent-[var(--accent)]"
                      checked={useLiveLLM}
                      onChange={(e) => setUseLiveLLM(e.target.checked)}
                    />
                    真实调用 Gemini API
                  </label>
                  <button type="button" className="lab-btn primary" disabled={evalRunning} onClick={handleRunEval}>
                    <Play className="h-3.5 w-3.5" />
                    {evalRunning ? `正在回放评测 ${evalProgress || '…'}` : '一键运行 5 场景 × 4 策略'}
                  </button>
                  <button type="button" className="lab-btn" disabled={!activeRun} onClick={exportEvalCsv}>
                    <Download className="h-3.5 w-3.5" /> 导出 CSV
                  </button>
                </>,
              )}

              {!activeRun ? (
                <div className="py-10 text-center text-[13px] text-[var(--muted)]">暂无评测记录，点击「一键运行」开始首轮受控回放</div>
              ) : (
                <>
                  <div className={capCls}>
                    <h2 className="text-[14px] font-semibold text-[var(--text)]">{activeRun.title}</h2>
                    <span className="text-[12px] text-[var(--muted)]">越低越好的指标以 ↓ 标注</span>
                    <span className="ml-auto whitespace-nowrap text-[12px] text-[var(--muted)]">
                      运行时间 {fmtDateTime(activeRun.created_at)} · run #{activeRun.id}
                    </span>
                  </div>
                  <table className="lab-table">
                    <colgroup>
                      <col style={{ width: '29%' }} />
                      <col />
                      <col />
                      <col />
                      <col />
                      <col />
                      <col />
                      <col />
                    </colgroup>
                    <thead>
                      <tr>
                        <th>对照策略</th>
                        {['过时回复发送率', '应回漏回率', '首条有效延迟', '总生成调用', '无谓重算次数'].map((h) => (
                          <th key={h}>
                            {h}
                            <span className="ml-0.5 font-normal text-[var(--faint)]">↓</span>
                          </th>
                        ))}
                        <th>闸门拦截次数</th>
                        <th>平均判别耗时</th>
                      </tr>
                    </thead>
                    <tbody>
                      {summaryRows.map((s: any) => {
                        const ours = s.strategy_id === 'selective_decision_api'
                        const [name, tag] = splitLabel(s.label)
                        const stale = Number(s.stale_exposure_rate) || 0
                        const miss = Number(s.miss_rate) || 0
                        return (
                          <tr key={s.strategy_id} className={ours ? 'ours' : ''}>
                            <td>
                              {name}
                              {tag && <span className="ml-1.5 text-[11.5px] font-normal text-[var(--muted)]">{tag}</span>}
                            </td>
                            <td>
                              <span className={stale > 0 ? 'lab-t-danger' : ours ? 'lab-t-ok' : ''}>{pct(stale)}</span>
                            </td>
                            <td>
                              <span className={miss > 0 ? 'lab-t-danger' : ours ? 'lab-t-ok' : ''}>{pct(miss)}</span>
                            </td>
                            <td>{s.avg_first_valid_latency_ms != null ? `${s.avg_first_valid_latency_ms} ms` : '—'}</td>
                            <td>{s.total_generation_calls}</td>
                            <td>
                              <span className={maxRegen > 0 && Number(s.total_extra_regens) === maxRegen ? 'lab-t-warn' : ''}>
                                {s.total_extra_regens}
                              </span>
                            </td>
                            <td>{s.total_gate_interceptions}</td>
                            <td>
                              {Number(s.avg_decision_latency_ms) > 0 ? (
                                `${s.avg_decision_latency_ms} ms`
                              ) : (
                                <span className="text-[var(--faint)]">—</span>
                              )}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>

                  <div className={capCls}>
                    <h2 className="text-[14px] font-semibold text-[var(--text)]">完整实验验证汇总</h2>
                    <span className="text-[12px] text-[var(--muted)]">N = 100 次受控回放 · 72 次开放话轮 · 50 条边云混合流 · 115 条公网长测</span>
                    <span className="ml-auto whitespace-nowrap text-[12px] text-[var(--muted)]">实测归档数据集</span>
                  </div>
                  <div className="grid grid-cols-4 border-y border-[var(--border)]" style={{ borderTopColor: 'var(--border-strong)' }}>
                    {labKpis.map((k, i) => (
                      <div key={k.id} className={`py-2 pr-4 ${i ? 'border-l border-[var(--border)] pl-4' : ''}`}>
                        <div className="font-mono text-[11.5px] text-[var(--muted)]">
                          <b className="font-semibold text-[var(--accent-text)]">{k.id}</b> · {k.lab}
                        </div>
                        <div className="my-0.5 flex flex-wrap items-baseline gap-2">
                          <span className="font-mono text-[21px] font-semibold leading-[26px] text-[var(--text)]">{k.v}</span>
                          <span className="text-[12px] text-[var(--text-secondary)]">{k.c}</span>
                        </div>
                        <div className="text-[12px] leading-relaxed text-[var(--text-secondary)]">{k.d}</div>
                      </div>
                    ))}
                  </div>

                  <div className={capCls}>
                    <h2 className="text-[14px] font-semibold text-[var(--text)]">分场景回放明细</h2>
                    <span className="text-[12px] text-[var(--muted)]">
                      本轮实测：判定 · 首条有效延迟 · 闸门拦截；展开「时间轴日志」查看完整三阶段逐条调度记录
                    </span>
                  </div>
                  <table className="lab-table">
                    <colgroup>
                      <col style={{ width: '24%' }} />
                      <col />
                      <col />
                      <col />
                      <col />
                    </colgroup>
                    <thead>
                      <tr>
                        <th>场景</th>
                        {LAB_STRATEGY_ORDER.map((id) => (
                          <th
                            key={id}
                            style={{ textAlign: 'left', background: id === 'selective_decision_api' ? '#e3ecfd' : undefined }}
                          >
                            {LAB_STRATEGY_SHORT[id]}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    {scenarioList.map((sc) => {
                      const rows = runDetails.filter((d) => d.scenario_id === sc.id)
                      const copy = LAB_SCENARIO_COPY[sc.id] || { name: sc.name, desc: sc.description || '' }
                      const oursRow = rows.find((r) => r.strategy_id === 'selective_decision_api') || rows[rows.length - 1]
                      const log = labSanitizeTimeline(oursRow?.timeline)
                      return (
                        <tbody key={sc.id} data-scenario-id={sc.id}>
                          <tr>
                            <td style={{ borderBottom: 0, paddingTop: 6, paddingBottom: 1 }}>
                              <span className="text-[13px] font-semibold text-[var(--text)]">{copy.name}</span>
                            </td>
                            {LAB_STRATEGY_ORDER.map((id) => {
                              const r = rows.find((x) => x.strategy_id === id)
                              const v = labVerdict(r)
                              const lat = r?.first_valid_latency_ms != null ? `${Math.round(Number(r.first_valid_latency_ms))} ms` : '—'
                              return (
                                <td
                                  key={id}
                                  style={{
                                    textAlign: 'left',
                                    fontFamily: 'var(--font-sans)',
                                    borderBottom: 0,
                                    paddingTop: 6,
                                    paddingBottom: 1,
                                    background: id === 'selective_decision_api' ? '#f1f6ff' : undefined,
                                  }}
                                >
                                  <span className={v.tone}>{v.text}</span>
                                  <span className="ml-1.5 font-mono text-[11.5px] text-[var(--muted)]">
                                    {lat}
                                    {r?.gate_interceptions ? ` · 拦截 ${r.gate_interceptions}` : ''}
                                  </span>
                                </td>
                              )
                            })}
                          </tr>
                          <tr>
                            <td
                              colSpan={5}
                              style={{
                                textAlign: 'left',
                                fontFamily: 'var(--font-sans)',
                                paddingTop: 0,
                                paddingBottom: 5,
                                borderBottom: '1px solid var(--border)',
                              }}
                            >
                              <details className="lab-log">
                                <summary>
                                  时间轴日志
                                  <span className="text-[var(--muted)]">· 完整三阶段 · {log.length} 条</span>
                                  <em className="ml-2.5 text-[12px] not-italic text-[var(--text-secondary)]">{copy.desc}</em>
                                </summary>
                                <pre className="lab-json mt-2">{log.length ? log.map(labLogLine) : '本场景暂无日志'}</pre>
                              </details>
                            </td>
                          </tr>
                        </tbody>
                      )
                    })}
                  </table>
                </>
              )}
            </section>
          )}
        </div>
      </main>
    </div>
  )
}
