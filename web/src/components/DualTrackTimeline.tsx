import React, { useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { fmtTime, type SchedulerState, type TraceItem } from '../lib/api'

const CORE_STAGES = new Set(['stage1_pre_gen', 'stage2_in_flight', 'stage3_send_gate', 'llm_generation'])

const TURN_LABELS: Record<string, string> = {
  allocated_bot: '点名AI',
  allocated_other: '他人对话',
  open_floor: '开放话轮',
}

interface DualCell {
  badge: string
  tone: 'accent' | 'ok' | 'warn' | 'danger' | 'muted'
  latency?: string
  body: string
  subtext?: string
  strike?: boolean
  dashed?: boolean
}

interface DualRow {
  key: string
  ts: number
  topicVersion: number
  taskId: string
  anchorText?: string
  connector: 'launch' | 'parallel_keep' | 'interrupt' | 'pass_send' | 'gate_block' | 'none'
  left: DualCell | null
  right: DualCell | null
  rawTraces: TraceItem[]
}

function buildDualRows(traces: TraceItem[]): DualRow[] {
  const asc = [...traces].filter((t) => CORE_STAGES.has(t.stage)).sort((a, b) => a.id - b.id)
  const consumedIds = new Set<number>()
  const rows: DualRow[] = []

  for (let i = 0; i < asc.length; i += 1) {
    const t = asc[i]
    if (consumedIds.has(t.id)) continue
    const det = t.detail || {}

    if (t.stage === 'stage1_pre_gen') {
      const sender = det.trigger_sender ? String(det.trigger_sender) : ''
      const trigTxt = det.trigger_text ? String(det.trigger_text) : ''
      const anchor = sender || trigTxt ? `${sender ? `${sender}：` : ''}${trigTxt}` : undefined
      const turnLabel = TURN_LABELS[String(det.turn_allocation || '')] || String(det.turn_allocation || '话轮评估')
      const overall = typeof det.overall_score === 'number' ? det.overall_score.toFixed(2) : undefined

      if (t.action === 'trigger_draft') {
        const pairedStart = asc.find(
          (x, idx) =>
            idx > i &&
            !consumedIds.has(x.id) &&
            x.stage === 'llm_generation' &&
            x.action === 'draft_start' &&
            ((t.task_id && x.task_id === t.task_id) ||
              (!t.task_id && x.topic_version === t.topic_version && x.created_at - t.created_at < 3)),
        )
        if (pairedStart) consumedIds.add(pairedStart.id)
        const effTaskId = t.task_id || pairedStart?.task_id || ''
        const modelName = pairedStart?.detail?.model ? String(pairedStart.detail.model) : '云端主模型'
        const targetNote = pairedStart?.detail?.draft_target
          ? String(pairedStart.detail.draft_target)
          : trigTxt
            ? `围绕「${trigTxt.slice(0, 24)}」组织回复`
            : '异步起草正式回复'

        rows.push({
          key: `s1-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: effTaskId,
          anchorText: anchor,
          connector: 'launch',
          left: {
            badge: 'S1 动机达标',
            tone: 'accent',
            latency: t.latency_ms !== null ? `${t.latency_ms.toFixed(0)}ms` : undefined,
            body: `${turnLabel}${overall ? ` · 动机 ${overall}` : ''} → 开启 v${t.topic_version}`,
            subtext: det.rule_note ? String(det.rule_note) : undefined,
          },
          right: {
            badge: `起草 v${t.topic_version}`,
            tone: 'accent',
            latency: modelName,
            body: targetNote,
            subtext: effTaskId || undefined,
          },
          rawTraces: pairedStart ? [t, pairedStart] : [t],
        })
      } else {
        rows.push({
          key: `s1-sil-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: '',
          anchorText: anchor,
          connector: 'none',
          left: {
            badge: 'S1 保持潜水',
            tone: 'muted',
            latency: t.latency_ms !== null ? `${t.latency_ms.toFixed(0)}ms` : undefined,
            body: `${turnLabel}${overall ? ` · 动机 ${overall}` : ''} → 不接话`,
            subtext: det.rule_note ? String(det.rule_note) : t.summary,
          },
          right: {
            badge: '按需休眠',
            tone: 'muted',
            dashed: true,
            body: '未唤醒云端生成模型',
          },
          rawTraces: [t],
        })
      }
      continue
    }

    if (t.stage === 'stage2_in_flight') {
      const sender = det.new_sender ? String(det.new_sender) : ''
      const msgTxt = det.new_msg_text || det.new_msg ? String(det.new_msg_text || det.new_msg) : ''
      const anchor = sender || msgTxt ? `新消息 · ${sender ? `${sender}：` : ''}${msgTxt}` : undefined
      const mutProb =
        typeof det.is_mutated_prob === 'number'
          ? det.is_mutated_prob.toFixed(2)
          : typeof det.is_mutated === 'number'
            ? det.is_mutated.toFixed(2)
            : undefined

      if (t.action === 'keep' || t.action === 'direct_send_ignore') {
        rows.push({
          key: `s2-keep-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          anchorText: anchor,
          connector: 'parallel_keep',
          left: {
            badge: t.action === 'keep' ? 'S2 判为无关' : '直发基线忽略',
            tone: 'ok',
            latency: t.latency_ms !== null ? `${t.latency_ms.toFixed(0)}ms` : undefined,
            body:
              t.action === 'keep'
                ? `keep${mutProb ? ` (变更率 ${mutProb})` : ''} · 保持 v${t.topic_version}`
                : '无在途判别，放行旧任务',
          },
          right: {
            badge: '继续生成',
            tone: 'ok',
            dashed: true,
            body: `不打断原任务 ${t.task_id || `v${t.topic_version}`}`,
            subtext: det.in_flight_draft ? String(det.in_flight_draft).slice(0, 32) : undefined,
          },
          rawTraces: [t],
        })
      } else if (t.action === 'merge_cap_stop') {
        rows.push({
          key: `s2-cap-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          anchorText: anchor,
          connector: 'gate_block',
          left: {
            badge: '状态机止损',
            tone: 'warn',
            body: t.summary,
          },
          right: {
            badge: '静默退出',
            tone: 'muted',
            dashed: true,
            body: '超合并等待上限，本轮放弃重算',
          },
          rawTraces: [t],
        })
      } else {
        const pairedCancel = asc.find(
          (x, idx) =>
            idx > i &&
            !consumedIds.has(x.id) &&
            x.stage === 'llm_generation' &&
            x.action === 'draft_cancelled' &&
            ((t.task_id && x.task_id === t.task_id) || Math.abs(x.created_at - t.created_at) < 2),
        )
        if (pairedCancel) consumedIds.add(pairedCancel.id)

        const oldVer = det.invalidated_version ?? pairedCancel?.topic_version ?? Math.max(1, t.topic_version - 1)
        const actMap: Record<string, string> = {
          rewrite: 'S2 更正重写',
          wait_merge: 'S2 挂起合并',
          abort: 'S2 判为已解',
          blind_cancel: '遇新即作废',
          abort_on_recall: '撤回联动中断',
        }
        const isWaitMerge = t.action === 'rewrite' || t.action === 'wait_merge' || t.action === 'blind_cancel'

        rows.push({
          key: `s2-int-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          anchorText: anchor,
          connector: 'interrupt',
          left: {
            badge: actMap[t.action] || `S2 ${t.action}`,
            tone: isWaitMerge ? 'warn' : 'danger',
            latency: t.latency_ms !== null ? `${t.latency_ms.toFixed(0)}ms` : undefined,
            body: `v${oldVer} → v${t.topic_version}${mutProb ? ` (变更率 ${mutProb})` : ''}`,
            subtext: isWaitMerge ? '旧版失效，进入合并等待窗口' : '无需继续回复，回到空闲态',
          },
          right: {
            badge: `取消 v${oldVer}`,
            tone: 'danger',
            latency: pairedCancel?.latency_ms ? `已跑 ${pairedCancel.latency_ms.toFixed(0)}ms` : undefined,
            body: isWaitMerge ? '请求取消旧任务，暂缓等补充' : `终止在途任务 ${t.task_id || ''}`,
            subtext: t.task_id || undefined,
            strike: true,
          },
          rawTraces: pairedCancel ? [t, pairedCancel] : [t],
        })
      }
      continue
    }

    if (t.stage === 'stage3_send_gate') {
      if (t.action === 'passed') {
        const bubbles: string[] = Array.isArray(det.bubbles) ? det.bubbles.map((b) => String(b)) : []
        const preview = bubbles.length > 0 ? `「${bubbles.join(' / ')}」` : t.summary
        const gateCheckMs = typeof det.gate_check_ms === 'number' ? det.gate_check_ms : null
        rows.push({
          key: `s3-pass-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          connector: 'pass_send',
          left: {
            badge: 'S3 闸门放行',
            tone: 'ok',
            latency: gateCheckMs !== null ? `${gateCheckMs.toFixed(2)}ms 闸门` : '零模型推理核对',
            body: `核对 v${t.topic_version} 与任务编号一致`,
            subtext: det.quote_reason ? String(det.quote_reason) : '无需额外模型推理',
          },
          right: {
            badge: `发出 (${bubbles.length || 1}条)`,
            tone: 'ok',
            latency: t.latency_ms !== null ? `生成 ${t.latency_ms.toFixed(0)}ms` : undefined,
            body: preview,
            subtext: det.model_used ? `${det.model_used}${det.total_tokens ? ` · ${det.total_tokens} tok` : ''}` : undefined,
          },
          rawTraces: [t],
        })
      } else if (t.action === 'intercepted' || t.action === 'mid_burst_truncated') {
        const discarded = det.discarded_draft ? String(det.discarded_draft) : ''
        rows.push({
          key: `s3-int-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          connector: 'gate_block',
          left: {
            badge: t.action === 'mid_burst_truncated' ? 'S3 中途截断' : 'S3 闸门拦截',
            tone: 'danger',
            latency: t.latency_ms !== null ? `${t.latency_ms.toFixed(2)}ms 闸门` : '零模型推理核对',
            body: String(det.reason || t.summary),
          },
          right: {
            badge: '丢弃过期草稿',
            tone: 'danger',
            strike: true,
            body: discarded ? `已拦下：「${discarded}」` : '过期返回结果已被丢弃',
          },
          rawTraces: [t],
        })
      } else {
        rows.push({
          key: `s3-err-${t.id}`,
          ts: t.created_at,
          topicVersion: t.topic_version,
          taskId: t.task_id,
          connector: 'gate_block',
          left: {
            badge: '链路异常',
            tone: 'danger',
            body: '生成或网关返回错误',
          },
          right: {
            badge: '未发出',
            tone: 'danger',
            body: t.summary,
          },
          rawTraces: [t],
        })
      }
      continue
    }

    if (t.stage === 'llm_generation') {
      rows.push({
        key: `llm-${t.id}`,
        ts: t.created_at,
        topicVersion: t.topic_version,
        taskId: t.task_id,
        connector: 'none',
        left: {
          badge: `状态机 v${t.topic_version}`,
          tone: 'muted',
          dashed: true,
          body: t.action === 'draft_cancelled' ? '已发出取消指令' : '监听在途新消息中',
        },
        right: {
          badge: t.action === 'draft_cancelled' ? '草稿已取消' : '云端起草中',
          tone: t.action === 'draft_cancelled' ? 'danger' : 'accent',
          strike: t.action === 'draft_cancelled',
          body: t.summary,
        },
        rawTraces: [t],
      })
    }
  }

  return rows
}

const LAB_MK: Record<DualCell['tone'], string> = {
  accent: 'accent',
  ok: 'ok',
  warn: 'warn',
  danger: 'danger',
  muted: 'neutral',
}

const LAB_CONNECTOR: Record<DualRow['connector'], { sym: string; cls: string; title: string }> = {
  launch: { sym: '→', cls: 'text-[var(--accent-text)]', title: '启动异步生成' },
  pass_send: { sym: '→', cls: 'text-[var(--ok-text)]', title: '版本核对通过放行发出' },
  interrupt: { sym: '⊘', cls: 'text-[var(--danger)]', title: '左轨打断取消右轨旧任务' },
  gate_block: { sym: '⊘', cls: 'text-[var(--danger)]', title: '发送闸门拦截' },
  parallel_keep: { sym: '∥', cls: 'text-[var(--muted)]', title: '并行互不干扰' },
  none: { sym: '·', cls: 'text-[var(--faint)]', title: '' },
}

function cleanTraceForDisplay(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(cleanTraceForDisplay)
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (k === 'detail_json' || k === 'raw_detail' || k === 'room_id' || k === 'created_at') continue
      if (v === null || v === undefined || v === '') continue
      out[k] = cleanTraceForDisplay(v)
    }
    return out
  }
  return value
}

function escHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function visualWidth(s: string): number {
  let n = 0
  for (let i = 0; i < s.length; i += 1) n += s.charCodeAt(i) > 255 ? 2 : 1
  return n
}

function packJsonLines(obj: Record<string, unknown>, indent: number, maxW: number): string[] {
  const pad = ' '.repeat(indent)
  const keys = Object.keys(obj)
  const lines: string[] = []
  let cur = ''
  const flush = () => {
    if (cur) lines.push(pad + cur)
    cur = ''
  }
  keys.forEach((k, i) => {
    const comma = i < keys.length - 1 ? ',' : ''
    const v = obj[k]
    const inline = JSON.stringify(v).replace(/":/g, '": ').replace(/,"/g, ', "')
    const pair = `"${k}": ${inline}${comma}`
    const isObj = v !== null && typeof v === 'object' && !Array.isArray(v)
    if (isObj && visualWidth(pair) > maxW - indent) {
      flush()
      lines.push(`${pad}"${k}": {`)
      lines.push(...packJsonLines(v as Record<string, unknown>, indent + 2, maxW))
      lines.push(`${pad}}${comma}`)
      return
    }
    if (cur && visualWidth(cur) + 1 + visualWidth(pair) > maxW - indent) flush()
    cur = cur ? `${cur} ${pair}` : pair
  })
  flush()
  return lines
}

function highlightJsonLine(line: string): string {
  return escHtml(line).replace(
    /"((?:[^"\\]|\\.)*)"(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)/g,
    (m, body: string | undefined, colon: string | undefined, bool: string | undefined, num: string | undefined) => {
      if (body !== undefined) return colon ? `<span class="k">"${body}"</span>${colon}` : `<span class="s">"${body}"</span>`
      if (bool) return `<span class="b">${bool}</span>`
      if (num) return `<span class="n">${num}</span>`
      return m
    },
  )
}

const LAB_JSON_SHOWN_ELSEWHERE = new Set(['new_sender', 'new_msg_text', 'new_msg', 'trigger_sender', 'trigger_text', 'bubbles', 'draft_target'])

function flattenTraceForDisplay(t: TraceItem, dropShown: boolean): Record<string, unknown> {
  const base = cleanTraceForDisplay(t) as Record<string, unknown>
  const detail = (base.detail && typeof base.detail === 'object' ? base.detail : {}) as Record<string, unknown>
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(base)) {
    if (k === 'detail' || (dropShown && k === 'summary')) continue
    out[k] = v
  }
  for (const [k, v] of Object.entries(detail)) {
    if (dropShown && LAB_JSON_SHOWN_ELSEWHERE.has(k)) continue
    if (k in out) continue
    out[k] = v
  }
  return out
}

function renderLabJson(rawTraces: TraceItem[], compact: boolean): string {
  const toHtml = (lines: string[]) => lines.map((l) => `<span class="ln">${highlightJsonLine(l)}</span>`).join('')
  if (compact) {
    const [primary, ...rest] = rawTraces
    const o = flattenTraceForDisplay(primary, true)
    if (rest.length > 0) {
      o.paired = rest
        .map((p) => `${p.stage}/${p.action}${p.latency_ms !== null ? ` · ${Math.round(p.latency_ms)}ms` : ''}`)
        .join('; ')
    }
    const body = packJsonLines(o, 0, 56)
    return toHtml(body.map((l, i) => (i === 0 ? '{ ' : '  ') + l + (i === body.length - 1 ? ' }' : '')))
  }
  return rawTraces
    .map((t) => {
      const body = packJsonLines(flattenTraceForDisplay(t, false), 0, 118)
      return toHtml(body.map((l, i) => (i === 0 ? '{ ' : '  ') + l + (i === body.length - 1 ? ' }' : '')))
    })
    .join('')
}

function LabCell({ cell, compact }: { cell: DualCell | null; compact?: boolean }) {
  if (!cell) return <div className="min-w-0 text-[12px] text-[var(--faint)]">—</div>
  const clip = compact ? 'truncate' : 'break-words'
  return (
    <div className="min-w-0">
      <div className="flex items-baseline gap-[7px] text-[12.5px] leading-[18px]">
        <span className={`lab-mk ${LAB_MK[cell.tone]} self-center`} />
        <span className="font-semibold text-[var(--text)]">{cell.badge}</span>
        {cell.latency && (
          <span className="lab-mono ml-auto whitespace-nowrap pl-1 text-[11.5px] text-[var(--muted)]">{cell.latency}</span>
        )}
      </div>
      <div
        title={compact ? cell.body : undefined}
        className={`mt-0.5 ${clip} text-[12px] leading-[1.5] ${
          cell.strike ? 'text-[var(--danger-text)] line-through decoration-[var(--danger)]/60' : 'text-[var(--text-secondary)]'
        }`}
      >
        {cell.body}
      </div>
      {cell.subtext && (
        <div
          title={compact ? cell.subtext : undefined}
          className={`lab-mono mt-0.5 ${compact ? 'truncate' : 'break-all'} text-[11px] leading-[1.45] text-[var(--muted)]`}
        >
          {cell.subtext}
        </div>
      )}
    </div>
  )
}

export function DualTrackTimeline({
  traces,
  scheduler,
  botTyping,
  botTypingStep,
  compact = false,
  labControlsSlotId,
}: {
  traces: TraceItem[]
  scheduler?: SchedulerState | null
  botTyping?: boolean
  botTypingStep?: string
  compact?: boolean
  labMode?: boolean
  labControlsSlotId?: string
}) {
  const [labSlot, setLabSlot] = useState<HTMLElement | null>(null)
  useEffect(() => {
    if (labControlsSlotId) setLabSlot(document.getElementById(labControlsSlotId))
  }, [labControlsSlotId])
  const [newestFirst, setNewestFirst] = useState<boolean>(true)

  const dualRows = useMemo(() => {
    const built = buildDualRows(traces)
    return newestFirst ? [...built].reverse() : built
  }, [traces, newestFirst])

  const isLiveActive = Boolean(scheduler && scheduler.phase !== 'idle') || Boolean(botTyping)

  const [labOpen, setLabOpen] = useState<Set<string> | null>(null)
  const labDefaultOpen = useMemo(() => {
    const hit = [...buildDualRows(traces)].reverse().find((r) => r.connector === 'interrupt')
    return new Set<string>(hit ? [hit.key] : [])
  }, [traces])
  const labOpenSet = labOpen ?? labDefaultOpen
  const toggleLabRow = (key: string) => {
    const next = new Set(labOpenSet)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    setLabOpen(next)
  }

  const shown = dualRows.slice(0, compact ? 24 : 80)
  const allOpen = shown.length > 0 && shown.every((r) => labOpenSet.has(r.key))
  const gridCols = 'grid-cols-[78px_minmax(0,1fr)_26px_minmax(0,1fr)]'
  const controls = (
    <span className="flex items-center gap-3.5 whitespace-nowrap text-[12px] text-[var(--muted)]">
      <span>
        轨迹 <span className="lab-mono text-[var(--text)]">{dualRows.length}</span>
      </span>
      <button
        type="button"
        onClick={() => setLabOpen(allOpen ? new Set() : new Set(shown.map((r) => r.key)))}
        className="cursor-pointer text-[var(--text-secondary)] hover:text-[var(--accent-text)]"
      >
        {allOpen ? '全部收起' : '全部展开'}
      </button>
      <button
        type="button"
        onClick={() => setNewestFirst((v) => !v)}
        title="切换『最新在上』或『最早在上（正序推演）』"
        className="cursor-pointer text-[var(--text-secondary)] hover:text-[var(--accent-text)]"
      >
        {newestFirst ? '最新在上 ↓' : '最早在上 ↑'}
      </button>
    </span>
  )

  return (
    <div className="text-[var(--text)]">
      {labSlot && createPortal(controls, labSlot)}
      <div className="sticky top-0 z-[2] bg-[var(--surface)]">
        {!labSlot && (
          <div className="flex items-center gap-3 border-b border-[var(--line-soft)] px-4 py-[5px] text-[12px] text-[var(--muted)]">
            <span className="font-semibold text-[var(--text-secondary)]">边云双轨调度轨迹</span>
            <span className="ml-auto">{controls}</span>
          </div>
        )}
        <div className={`grid ${gridCols} border-b border-[var(--border)] px-4 py-[5px] text-[12px] text-[var(--text-secondary)]`}>
          <span className="text-[var(--muted)]">轨迹</span>
          <span className="font-semibold">
            近端控制面 <small className="font-normal text-[var(--muted)]">· 决策与闸门</small>
          </span>
          <span className="text-center text-[var(--faint)]">∥</span>
          <span className="font-semibold">
            云端生成面 <small className="font-normal text-[var(--muted)]">· 起草与发送</small>
          </span>
        </div>
      </div>

      {isLiveActive && (
        <div className={`grid ${gridCols} border-b border-[var(--line-soft)] bg-[var(--accent-soft)]/60 px-4 py-2 text-[12px]`}>
          <div className="flex items-start gap-1.5 pt-[3px]">
            <span className="mt-[3px] h-[7px] w-[7px] animate-pulse rounded-full bg-[var(--accent)]" />
            <span className="lab-mono text-[11.5px] font-semibold text-[var(--accent-text)]">LIVE v{scheduler?.topic_version ?? 1}</span>
          </div>
          <div className="min-w-0 break-words text-[var(--text)]">
            {scheduler?.phase === 'debouncing' && `防抖攒批窗口 (${scheduler.window_remaining_s.toFixed(1)}s)`}
            {scheduler?.phase === 'merging' && `S2 合并等待窗口 (${scheduler.window_remaining_s.toFixed(1)}s)`}
            {scheduler?.phase === 'stage1_evaluating' && 'S1 话轮与动机打分中'}
            {scheduler?.phase === 'drafting' && '监听新消息 · 准备并行判别'}
            {scheduler?.phase === 'sending_bubbles' && '逐条气泡发出前校验版本闸门'}
            {(!scheduler || scheduler.phase === 'idle') && '状态机监控中'}
          </div>
          <div className="text-center text-[var(--accent-text)]">∥</div>
          <div className="min-w-0 break-words text-[var(--text)]">
            {botTyping
              ? botTypingStep || '云端正在起草回复草稿'
              : scheduler?.in_flight_summary
                ? `起草：${scheduler.in_flight_summary}`
                : '等待左轨稳定后按需触发'}
            {scheduler?.active_task_id && (
              <div className="lab-mono mt-0.5 text-[11px] text-[var(--muted)]">{scheduler.active_task_id}</div>
            )}
          </div>
        </div>
      )}

      {shown.length === 0 ? (
        <div className="px-4 py-8 text-center text-[12px] text-[var(--muted)]">
          暂无核心调度轨迹。在群里发消息、改口或插聊，即可观察左右双轨协同过程。
        </div>
      ) : (
        <div>
          {shown.map((row, idx) => {
            const open = labOpenSet.has(row.key)
            const stepNum = (newestFirst ? dualRows.length - idx - 1 : idx) + 1
            const conn = LAB_CONNECTOR[row.connector]
            const isFirst = idx === 0
            const isLast = idx === shown.length - 1
            return (
              <div
                key={row.key}
                onClick={(e) => {
                  if ((e.target as HTMLElement).closest('[data-json]')) return
                  toggleLabRow(row.key)
                }}
                className={`group grid ${gridCols} cursor-pointer border-b border-[var(--line-soft)] px-4 py-2 transition-colors hover:bg-[#f7f9fc] ${
                  open ? 'bg-[#fafbfd]' : ''
                }`}
              >
                <div
                  className="relative pl-4 text-[11.5px] leading-[17px] text-[var(--muted)]"
                  style={{ gridRow: `span ${(row.anchorText ? 1 : 0) + 1 + (open ? 1 : 0)}` }}
                >
                  <span
                    className="absolute left-[4px] w-px bg-[var(--border)]"
                    style={{ top: isFirst ? 6 : -9, bottom: isLast ? 'auto' : -10, height: isLast ? 17 : undefined }}
                  />
                  <span
                    className={`absolute left-px top-[4px] h-[7px] w-[7px] rounded-full border ${
                      open ? 'border-[var(--accent)] bg-[var(--accent)]' : 'border-[var(--muted)] bg-[var(--surface)]'
                    }`}
                  />
                  <span className="lab-mono font-semibold text-[var(--text)]">T{stepNum}</span>{' '}
                  <span className="lab-mono">v{row.topicVersion}</span>{' '}
                  <span className={`inline-block text-[var(--faint)] transition-transform ${open ? 'rotate-90 text-[var(--text-secondary)]' : ''}`}>
                    ›
                  </span>
                  <br />
                  <span className="lab-mono">{fmtTime(row.ts)}</span>
                </div>

                {row.anchorText && (
                  <div
                    title={compact ? row.anchorText : undefined}
                    className={`col-span-3 col-start-2 mb-1 ${compact ? 'truncate' : 'break-words'} text-[12px] leading-[1.5] text-[var(--muted)]`}
                  >
                    触发 · <span className="text-[var(--text-secondary)]">{row.anchorText}</span>
                  </div>
                )}

                <LabCell cell={row.left} compact={compact} />
                <div className="relative flex justify-center" title={conn.title}>
                  <span className="lab-mono relative z-[1] bg-transparent px-0.5 text-[13px] leading-[18px] font-semibold">
                    <span className={conn.cls}>{conn.sym}</span>
                  </span>
                </div>
                <LabCell cell={row.right} compact={compact} />

                {open && (
                  <div data-json className="col-span-3 col-start-2 mt-2 cursor-text">
                    <pre className="lab-json" dangerouslySetInnerHTML={{ __html: renderLabJson(row.rawTraces, compact) }} />
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
