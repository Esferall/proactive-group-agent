import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowDown,
  AtSign,
  Bot,
  Copy,
  CornerUpLeft,
  Eraser,
  ImagePlus,
  RotateCcw,
  Sparkles,
  X,
} from 'lucide-react'
import {
  apiRequest,
  fmtTime,
  uploadImageFile,
  type BotConfig,
  type ChatMessage,
  type MediaItem,
  type MentionItem,
  type RosterMember,
  type SchedulerState,
  type TraceItem,
  type UserInfo,
} from '../lib/api'
import { DualTrackTimeline } from './DualTrackTimeline'

const PHASE_LABELS: Record<string, { label: string; tone: string }> = {
  idle: { label: '空闲潜水', tone: 'bg-[var(--surface-alt)] text-[var(--muted)]' },
  debouncing: { label: '防抖攒批中', tone: 'bg-[var(--warn-soft)] text-[var(--warn)]' },
  stage1_evaluating: { label: 'Stage1 动机判别', tone: 'bg-[var(--accent-soft)] text-[var(--accent)]' },
  drafting: { label: '异步起草回复中', tone: 'bg-[var(--accent-soft)] text-[var(--accent)]' },
  merging: { label: 'Stage2 合并窗口', tone: 'bg-[var(--warn-soft)] text-[var(--warn)]' },
  sending_bubbles: { label: '多气泡分段发送', tone: 'bg-[var(--ok-soft)] text-[var(--ok)]' },
}

interface LocalPendingMedia extends MediaItem {
  localId: string
}

export function ChatRoomView({
  currentUser,
  messages,
  members,
  scheduler,
  traces,
  botConfig,
  botTyping,
  botTypingStep,
  typingUsers,
  onUpdateBotConfig,
  showToast,
}: {
  currentUser: UserInfo
  messages: ChatMessage[]
  members: RosterMember[]
  scheduler: SchedulerState | null
  traces: TraceItem[]
  botConfig: BotConfig | null
  botTyping: boolean
  botTypingStep: string
  typingUsers: string[]
  onUpdateBotConfig?: (patch: Partial<BotConfig>) => Promise<void>
  showToast: (msg: string, kind?: 'ok' | 'err') => void
}) {
  const [text, setText] = useState('')
  const [quoteMsg, setQuoteMsg] = useState<ChatMessage | null>(null)
  const [mentions, setMentions] = useState<MentionItem[]>([])
  const [pendingMedia, setPendingMedia] = useState<LocalPendingMedia[]>([])
  const [sending, setSending] = useState(false)
  const [uploading, setUploading] = useState(false)
  const localMediaSeqRef = useRef(0)

  const [showMentionPopover, setShowMentionPopover] = useState(false)
  const [activeActionMsgId, setActiveActionMsgId] = useState<number | null>(null)
  const [showScrollBottom, setShowScrollBottom] = useState(false)
  const [lightboxMedia, setLightboxMedia] = useState<MediaItem | null>(null)

  const scrollRef = useRef<HTMLDivElement | null>(null)
  const listInnerRef = useRef<HTMLDivElement | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const stickBottomRef = useRef(true)
  const lastScrollTopRef = useRef(0)
  const sendingRef = useRef(false)

  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    if (!text) {
      el.style.height = '36px'
      return
    }
    el.style.height = 'auto'
    el.style.height = `${Math.min(116, Math.max(36, el.scrollHeight))}px`
  }, [text])

  const snapToBottom = useCallback(() => {
    const el = scrollRef.current
    if (!el || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
    lastScrollTopRef.current = el.scrollTop
    setShowScrollBottom(false)
  }, [])

  useEffect(() => {
    if (!stickBottomRef.current) return
    snapToBottom()
    let raf2 = 0
    const raf1 = requestAnimationFrame(() => {
      snapToBottom()
      raf2 = requestAnimationFrame(snapToBottom)
    })
    return () => {
      cancelAnimationFrame(raf1)
      if (raf2) cancelAnimationFrame(raf2)
    }
  }, [messages.length, botTyping, snapToBottom])

  useEffect(() => {
    const scroller = scrollRef.current
    const inner = listInnerRef.current
    if (!scroller || !inner || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => {
      if (stickBottomRef.current) {
        snapToBottom()
      }
    })
    ro.observe(scroller)
    ro.observe(inner)
    return () => ro.disconnect()
  }, [snapToBottom])

  useEffect(() => {
    if (!quoteMsg) return
    const latest = messages.find((m) => m.id === quoteMsg.id)
    if (latest?.recalled) {
      setQuoteMsg(null)
    }
  }, [messages, quoteMsg])

  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    const curTop = el.scrollTop
    const prevTop = lastScrollTopRef.current
    lastScrollTopRef.current = curTop
    const dist = el.scrollHeight - curTop - el.clientHeight
    if (curTop < prevTop - 2 && dist > 48) {
      stickBottomRef.current = false
    } else if (dist < 48) {
      stickBottomRef.current = true
    }
    setShowScrollBottom(!stickBottomRef.current && dist > 180)
  }

  const scrollToBottomSmooth = () => {
    const el = scrollRef.current
    if (!el) return
    stickBottomRef.current = true
    setShowScrollBottom(false)
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }

  const handleCopyText = async (content: string) => {
    try {
      await navigator.clipboard.writeText(content)
      showToast('已复制消息文本')
    } catch {
      showToast('当前浏览器未授权剪贴板复制', 'err')
    }
  }

  const hasExactMentionToken = (src: string, nick: string): boolean => {
    if (!nick) return false
    const esc = nick.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    return new RegExp(`(?:^|[\\s，,。！？!?：:])@${esc}(?=$|\\s|[，,。！？!?：:])`).test(src)
  }

  const insertMention = (m: RosterMember) => {
    const token = `@${m.nickname} `
    if (!hasExactMentionToken(text, m.nickname)) {
      setText((prev) => `${prev}${prev && !prev.endsWith(' ') ? ' ' : ''}${token}`)
    }
    setMentions((prev) => {
      if (prev.some((x) => x.username === m.username)) return prev
      return [...prev, { username: m.username, nickname: m.nickname, is_bot: m.is_bot }]
    })
    setShowMentionPopover(false)
    textareaRef.current?.focus()
  }

  const handleSend = async () => {
    if (sendingRef.current) return
    const rawSnapshot = text
    const contentToSend = rawSnapshot.trim()
    const stagedSlice = pendingMedia.slice(0, 4)
    const sentLocalIds = new Set(stagedSlice.map((x) => x.localId))
    const mediaToSend: MediaItem[] = stagedSlice
    const quoteIdSnapshot = quoteMsg?.id || null
    if (!contentToSend && mediaToSend.length === 0) return

    const activeMentions: MentionItem[] = []
    for (const m of mentions) {
      if (hasExactMentionToken(contentToSend, m.nickname)) {
        activeMentions.push(m)
      }
    }
    const sortedMembers = [...members].sort((a, b) => b.nickname.length - a.nickname.length)
    for (const mem of sortedMembers) {
      if (hasExactMentionToken(contentToSend, mem.nickname) && !activeMentions.some((x) => x.username === mem.username)) {
        activeMentions.push({ username: mem.username, nickname: mem.nickname, is_bot: mem.is_bot })
      }
    }

    sendingRef.current = true
    setSending(true)
    try {
      await apiRequest('/api/rooms/main/messages', {
        method: 'POST',
        body: JSON.stringify({
          content: contentToSend,
          quote_msg_id: quoteIdSnapshot,
          mentions: activeMentions,
          media: mediaToSend,
        }),
      })
      setText((cur) => (cur === rawSnapshot ? '' : cur.startsWith(rawSnapshot) ? cur.slice(rawSnapshot.length) : cur))
      setPendingMedia((cur) => cur.filter((x) => !sentLocalIds.has(x.localId)))
      setMentions([])
      setQuoteMsg((cur) => (cur?.id === quoteIdSnapshot ? null : cur))
      stickBottomRef.current = true
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    } finally {
      sendingRef.current = false
      setSending(false)
    }
  }

  const appendLocalMedia = (uploaded: MediaItem) => {
    localMediaSeqRef.current += 1
    const entry: LocalPendingMedia = { ...uploaded, localId: `lm-${Date.now()}-${localMediaSeqRef.current}` }
    setPendingMedia((prev) => (prev.length >= 4 ? prev : [...prev, entry]))
  }

  const handlePaste = async (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = Array.from(e.clipboardData?.items || [])
    const imgItem = items.find((it) => it.type.startsWith('image/'))
    if (!imgItem) return
    e.preventDefault()
    if (pendingMedia.length >= 4) {
      showToast('单条消息最多附带 4 张图片', 'err')
      return
    }
    const file = imgItem.getAsFile()
    if (!file) return
    setUploading(true)
    try {
      const uploaded = await uploadImageFile(file, { summary: '粘贴截图' })
      appendLocalMedia(uploaded)
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    } finally {
      setUploading(false)
    }
  }

  const handleUploadImage = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    e.target.value = ''
    if (!file) return
    if (pendingMedia.length >= 4) {
      showToast('单条消息最多附带 4 张图片', 'err')
      return
    }
    setUploading(true)
    try {
      const uploaded = await uploadImageFile(file, { summary: '' })
      appendLocalMedia(uploaded)
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    } finally {
      setUploading(false)
    }
  }

  const handleRecall = async (msgId: number) => {
    try {
      await apiRequest(`/api/messages/${msgId}/recall`, { method: 'POST' })
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    }
  }

  const handleClearContext = async () => {
    try {
      await apiRequest('/api/rooms/main/clear', { method: 'POST' })
      showToast('已插入 /clear 上下文截断线')
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), 'err')
    }
  }

  const phaseMeta = PHASE_LABELS[scheduler?.phase || 'idle'] || PHASE_LABELS.idle
  const botMember = members.find((m) => m.is_bot)
  const onlineCount = members.filter((m) => m.online).length

  const labTelemetry = useMemo(() => {
    let latestEdgeMs: number | null = null
    let latestCloudMs: number | null = null
    let silentCount = 0
    let cancelCount = 0
    let gateBlockCount = 0
    for (const t of traces) {
      if (latestEdgeMs === null && (t.stage === 'stage1_pre_gen' || t.stage === 'stage2_in_flight') && t.latency_ms !== null && t.latency_ms > 5) {
        latestEdgeMs = t.latency_ms
      }
      if (
        latestCloudMs === null &&
        t.stage === 'stage3_send_gate' &&
        t.action === 'passed' &&
        ((t.detail && typeof t.detail.gen_latency_ms === 'number' && t.detail.gen_latency_ms > 5) ||
          (t.latency_ms !== null && t.latency_ms > 5))
      ) {
        latestCloudMs =
          t.detail && typeof t.detail.gen_latency_ms === 'number' && t.detail.gen_latency_ms > 5
            ? t.detail.gen_latency_ms
            : t.latency_ms
      }
      if (t.stage === 'stage1_pre_gen' && t.action !== 'trigger_draft') silentCount += 1
      if (t.stage === 'stage2_in_flight' && (t.action === 'rewrite' || t.action === 'abort_on_recall' || t.action === 'merge_cap_stop')) {
        cancelCount += 1
      }
      if (t.stage === 'stage3_send_gate' && (t.action === 'intercepted' || t.action === 'mid_burst_truncated')) {
        gateBlockCount += 1
      }
    }
    return { latestEdgeMs, latestCloudMs, silentCount, cancelCount, gateBlockCount }
  }, [traces])

  const activeStageStep = useMemo(() => {
    const p = scheduler?.phase || 'idle'
    if (p === 'debouncing' || p === 'stage1_evaluating') return 1
    if (p === 'drafting' || p === 'merging') return 2
    if (p === 'sending_bubbles') return 3
    return 0
  }, [scheduler?.phase])

  const labGateByMsg = useMemo(() => {
    const out = new Map<number, string>()
    const gates = traces.filter((t) => t.stage === 'stage3_send_gate')
    for (const msg of messages) {
      if (msg.sender_type !== 'bot' || msg.recalled) continue
      const hit =
        gates.find((g) => msg.task_id && g.task_id === msg.task_id) ||
        gates.find((g) => g.topic_version === msg.topic_version && Math.abs(g.created_at - msg.created_at) < 15)
      if (!hit) continue
      if (hit.action === 'passed') {
        const genMs = typeof hit.detail?.gen_latency_ms === 'number' ? hit.detail.gen_latency_ms : hit.latency_ms
        out.set(msg.id, `闸门放行 · v${hit.topic_version}${genMs ? ` · 云端起草 ${Math.round(genMs)}ms` : ''}`)
      } else {
        out.set(msg.id, `闸门${hit.action === 'mid_burst_truncated' ? '中途截断' : '拦截'} · v${hit.topic_version}`)
      }
    }
    return out
  }, [traces, messages])

  const renderLabContent = (content: string) =>
    content.split(/(@[^\s@，。,.:：！!？?]+)/g).map((part, i) =>
      part.startsWith('@') ? (
        <span key={i} className="font-medium text-[var(--accent-text)]">
          {part}
        </span>
      ) : (
        <React.Fragment key={i}>{part}</React.Fragment>
      ),
    )

  const labMotive = useMemo(() => {
    const top = scheduler?.reservoir?.[0]
    if (top) {
      return { sender: top.sender, ts: top.ts, overall: top.overall, selected: top.selected, turnMode: top.turn_mode, scores: top.scores }
    }
    const s1 = [...traces].sort((a, b) => b.id - a.id).find((t) => t.stage === 'stage1_pre_gen' && typeof t.detail?.overall_score === 'number')
    if (!s1) return null
    const d = s1.detail as Record<string, unknown>
    const sc = d.scores as Record<string, unknown> | undefined
    const num = (v: unknown) => (typeof v === 'number' ? v : 0)
    return {
      sender: String(d.trigger_sender || ''),
      ts: s1.created_at,
      overall: num(d.overall_score),
      selected: s1.action === 'trigger_draft',
      turnMode: String(d.turn_allocation || ''),
      scores:
        sc && typeof sc === 'object'
          ? { relevance: num(sc.relevance), info_gap: num(sc.info_gap), urgency: num(sc.urgency), balance: num(sc.balance) }
          : null,
    }
  }, [scheduler?.reservoir, traces])

  const labTopicVersion = useMemo(() => {
    if (scheduler && (scheduler.phase !== 'idle' || Boolean(scheduler.active_task_id))) {
      return scheduler.topic_version ?? 1
    }
    const latestTrace = traces[0]
    const latestMsg = messages.length > 0 ? messages[messages.length - 1] : null
    if (latestTrace && latestMsg) {
      return latestTrace.created_at >= latestMsg.created_at ? latestTrace.topic_version : latestMsg.topic_version
    }
    if (latestTrace) return latestTrace.topic_version
    if (latestMsg) return latestMsg.topic_version
    return scheduler?.topic_version ?? 1
  }, [scheduler, traces, messages])

  const labStrategyLabel =
    botConfig?.scheduling_strategy === 'cancel_on_any'
      ? '基线2：遇新即作废'
      : botConfig?.scheduling_strategy === 'direct_send'
        ? '基线1：生成后直发'
        : '完整三阶段调度'

  const isAdmin = currentUser.role === 'admin'

  return (
    <div className="relative flex h-full overflow-hidden bg-[var(--bg)]">
      {/* Left Member Roster */}
      <aside className="hidden w-[200px] shrink-0 flex-col overflow-y-auto bg-[var(--surface-alt)] md:flex">
        <div className="px-4 pt-3.5 pb-3">
          <div className="text-[14px] font-semibold text-[var(--text)]">研学小组 · 异步群聊</div>
          <div className="mt-0.5 text-[12px] text-[var(--muted)]">
            {members.length} 位成员 · {onlineCount} 在线
          </div>
        </div>
        <div className="px-4 pt-2 pb-1 text-[11.5px] text-[var(--muted)]">成员 · 点击 @提及</div>
        {members.map((m) => (
          <button
            key={m.username}
            type="button"
            onClick={() => insertMention(m)}
            title={`点击在输入框 @${m.nickname}`}
            className={`flex w-full cursor-pointer items-center gap-2.5 px-4 py-[7px] text-left transition-colors hover:bg-[var(--surface-hover)] ${
              m.is_bot ? 'bg-[#e2e8f2]' : ''
            }`}
          >
            <span className="relative shrink-0">
              <span
                className="grid h-8 w-8 place-items-center rounded-[6px] text-[13px] font-medium text-white"
                style={{ backgroundColor: m.is_bot ? 'var(--accent)' : m.avatar_color }}
              >
                {m.is_bot ? <Bot className="h-4 w-4" /> : m.nickname.slice(0, 1)}
              </span>
              <span
                className={`absolute -right-0.5 -bottom-0.5 h-2.5 w-2.5 rounded-full border-2 border-[var(--surface-alt)] ${
                  m.online || m.is_bot ? 'bg-[var(--ok)]' : 'bg-[#c2c9d4]'
                }`}
              />
            </span>
            <span className="min-w-0">
              <span className="flex items-center gap-1.5 text-[13px] leading-[18px] text-[var(--text)]">
                <span className="break-all">{m.nickname}</span>
                {m.is_bot && <span className="text-[10.5px] font-semibold tracking-[0.3px] text-[var(--accent-text)]">AI</span>}
                {m.username === currentUser.username && <span className="text-[11px] text-[var(--muted)]">我</span>}
              </span>
              <span className="block text-[11.5px] leading-4 text-[var(--muted)]">
                {m.is_bot ? `${phaseMeta.label} · v${labTopicVersion}` : m.online ? '在线' : '离线'}
              </span>
            </span>
          </button>
        ))}
        <div className="mt-auto border-t border-[var(--border)] px-4 pt-3 pb-3.5 text-[11.5px] leading-[1.75] text-[var(--muted)]">
          接入智能体 <b className="font-medium text-[var(--text-secondary)]">{botMember?.nickname || 'EdgeAgent'}</b>
          <br />
          触发方式 <b className="font-medium text-[var(--text-secondary)]">@提及 / 开放话轮</b>
          <br />
          部署形态 <b className="font-medium text-[var(--text-secondary)]">近端控制 + 云端生成</b>
        </div>
      </aside>

      {/* Center Group Chat Stream */}
      <div className="relative flex min-w-0 flex-1 flex-col">
        <div className="flex h-10 shrink-0 items-center gap-3 whitespace-nowrap border-b border-[var(--border)] bg-[var(--surface)] pl-[18px] pr-4 text-[12px]">
          <div className="flex shrink-0 items-center gap-1.5 text-[var(--text-secondary)]" title="三阶段调度状态">
            {(
              [
                [1, 'S1', '动机门槛'],
                [2, 'S2', scheduler?.phase === 'merging' ? `合并 ${scheduler.window_remaining_s.toFixed(1)}s` : '在途判别'],
                [3, 'S3', '发送闸门'],
              ] as const
            ).map(([step, key, label], i) => {
              const active = activeStageStep === step
              const merging = step === 2 && scheduler?.phase === 'merging'
              const dot = active ? (merging ? 'bg-[var(--warn)]' : step === 3 ? 'bg-[var(--ok)]' : 'bg-[var(--accent)]') : 'bg-[var(--neutral-mk)]'
              const txt = active ? (merging ? 'text-[var(--warn-text)]' : step === 3 ? 'text-[var(--ok-text)]' : 'text-[var(--accent-text)]') : ''
              return (
                <React.Fragment key={key}>
                  {i > 0 && <span className="text-[var(--faint)]">›</span>}
                  <span className={`inline-flex items-center gap-[5px] ${active ? `font-semibold ${txt}` : ''}`}>
                    <span className={`h-[7px] w-[7px] rounded-full ${dot} ${active ? 'animate-pulse' : ''}`} />
                    <span className="lab-mono text-[11.5px] text-[var(--text)]">{key}</span>
                    {label}
                  </span>
                </React.Fragment>
              )
            })}
          </div>
          <span className="flex-1" />
          {botConfig && (
            <label className="flex shrink-0 items-center gap-1.5 text-[var(--muted)]">
              策略
              <select
                aria-label="调度策略切换"
                value={botConfig.scheduling_strategy}
                disabled={!isAdmin || !onUpdateBotConfig}
                onChange={(e) => {
                  if (isAdmin && onUpdateBotConfig) {
                    void onUpdateBotConfig({ scheduling_strategy: e.target.value })
                  }
                }}
                title={isAdmin ? '实时切换在途调度策略以对比群聊表现' : '仅管理员账号可切换调度策略'}
                className="cursor-pointer rounded-[4px] border border-[var(--border)] bg-[var(--surface)] px-1.5 py-[3px] text-[12px] text-[var(--text)] outline-none focus:border-[var(--accent)] disabled:cursor-not-allowed disabled:opacity-70"
              >
                <option value="selective_three_stage">完整三阶段调度</option>
                <option value="cancel_on_any">基线2：遇新即作废</option>
                <option value="direct_send">基线1：生成后直发</option>
              </select>
            </label>
          )}
          <button
            type="button"
            onClick={handleClearContext}
            title="插入上下文截断线（不删除历史消息，开启新一轮干净语境）"
            className="inline-flex shrink-0 items-center gap-1 rounded-[4px] border border-[var(--border)] bg-[var(--surface)] px-2 py-[3px] text-[11.5px] text-[var(--text-secondary)] hover:border-[var(--danger)] hover:text-[var(--danger)] cursor-pointer"
          >
            <Eraser className="h-3 w-3" /> /clear
          </button>
          <span className="flex shrink-0 items-center gap-[5px] text-[var(--text-secondary)]">
            <span
              className={`h-[7px] w-[7px] rounded-full ${
                (scheduler?.phase || 'idle') === 'idle' ? 'bg-[var(--neutral-mk)]' : 'animate-pulse bg-[var(--accent)]'
              }`}
            />
            {phaseMeta.label}
          </span>
          <span className="lab-mono shrink-0 border-l border-[var(--border)] pl-2.5 text-[12px] text-[var(--text)]">
            v{labTopicVersion}
            {scheduler?.active_task_id ? <span className="text-[var(--muted)]"> · {scheduler.active_task_id}</span> : null}
          </span>
        </div>

        {/* Message List */}
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          onClick={() => {
            if (activeActionMsgId !== null) setActiveActionMsgId(null)
            if (showMentionPopover) setShowMentionPopover(false)
          }}
          className="flex-1 overflow-y-auto px-0 pt-2 pb-3"
        >
          <div ref={listInnerRef} className="flex min-h-full flex-col gap-2.5 px-5">
            {messages.length === 0 && (
              <div className="my-auto text-center text-xs text-[var(--muted)]">
                等待群聊消息接入，右侧双轨监控台将同步记录三阶段判定与异步生成轨迹
              </div>
            )}

            {messages.map((msg) => {
              if (msg.clear_context_marker) {
                return (
                  <div key={msg.id} className="my-1 flex items-center gap-3 text-[11px] text-[var(--muted)]">
                    <div className="h-px flex-1 bg-[var(--border)]" />
                    <span className="rounded-full border border-[var(--border)] bg-[var(--surface)] px-3 py-0.5">
                      /clear 上下文截断边界 · {fmtTime(msg.created_at)}
                    </span>
                    <div className="h-px flex-1 bg-[var(--border)]" />
                  </div>
                )
              }

              if (msg.recalled) {
                return (
                  <div key={msg.id} className="my-0.5 text-center">
                    <span className="inline-block rounded-[4px] bg-[var(--surface-alt)] px-3 py-[3px] text-[11.5px] text-[var(--muted)]">
                      {msg.sender_nickname} 撤回了一条消息 · {fmtTime(msg.created_at)}
                    </span>
                  </div>
                )
              }

              const isBot = msg.sender_type === 'bot'
              const labTrace = isBot ? labGateByMsg.get(msg.id) : undefined

              return (
                <div key={msg.id} className="group flex flex-row gap-2 md:gap-2.5 lab-card-in">
                  <div
                    className="mt-0.5 grid h-8 w-8 shrink-0 place-items-center rounded-[6px] text-[13px] font-medium text-white"
                    style={{ backgroundColor: isBot ? 'var(--accent)' : msg.avatar_color }}
                  >
                    {isBot ? <Bot className="h-4 w-4" /> : msg.sender_nickname.slice(0, 1)}
                  </div>

                  <div className="flex max-w-[82%] flex-col items-start">
                    <div className="mb-[3px] flex items-baseline gap-2 text-[12px] leading-[18px] text-[var(--muted)]">
                      <span className="text-[var(--text-secondary)]">{msg.sender_nickname}</span>
                      {isBot && <span className="-ml-1 text-[10.5px] font-semibold tracking-[0.3px] text-[var(--accent-text)]">AI</span>}
                      {isBot && <span className="lab-mono text-[11px]">v{msg.topic_version}</span>}
                      <span className="lab-mono text-[11.5px]">{fmtTime(msg.created_at)}</span>
                    </div>

                    <div className="flex flex-row items-center gap-1.5">
                      <div
                        onClick={(e) => {
                          e.stopPropagation()
                          setActiveActionMsgId((cur) => (cur === msg.id ? null : msg.id))
                        }}
                        className={`cursor-default rounded-[3px_10px_10px_10px] px-3 py-[7px] text-[14px] leading-[1.62] text-[var(--text)] ${
                          isBot ? 'border border-[var(--bubble-bot-border)] bg-[var(--bubble-bot)]' : 'bg-[var(--bubble-human)]'
                        }`}
                      >
                        {msg.quote_preview?.id && (
                          <div className="mb-1.5 rounded-lg border-l-2 border-[var(--accent)] bg-[var(--surface-alt)] px-2.5 py-1 text-xs text-[var(--text-secondary)]">
                            <span className="font-medium">{msg.quote_preview.sender_nickname}：</span>
                            {msg.quote_preview.recalled ? '（消息已撤回）' : msg.quote_preview.content}
                          </div>
                        )}

                        {msg.content && <div className="whitespace-pre-wrap break-words">{renderLabContent(msg.content)}</div>}

                        {msg.media && msg.media.length > 0 && (
                          <div className={`flex flex-wrap gap-2 ${msg.content ? 'mt-2' : ''}`}>
                            {msg.media.map((m) => (
                              <div key={m.sha256} className="relative group/img">
                                <img
                                  src={`/api/media/${m.sha256}`}
                                  alt={m.summary}
                                  onLoad={snapToBottom}
                                  onError={snapToBottom}
                                  onClick={(e) => {
                                    e.stopPropagation()
                                    setLightboxMedia(m)
                                  }}
                                  className="max-h-56 md:max-h-60 rounded-xl border border-[var(--border)] object-contain cursor-zoom-in"
                                />
                              </div>
                            ))}
                          </div>
                        )}
                      </div>

                      <div className="hidden md:flex invisible items-center gap-1 text-[11px] text-[var(--muted)] group-hover:visible">
                        <button
                          type="button"
                          title="引用回复"
                          onClick={() => {
                            setQuoteMsg(msg)
                            textareaRef.current?.focus()
                          }}
                          className="rounded p-1 hover:bg-[var(--surface-alt)] hover:text-[var(--text)] cursor-pointer"
                        >
                          <CornerUpLeft className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          title="撤回该消息"
                          onClick={() => handleRecall(msg.id)}
                          className="rounded p-1 hover:bg-[var(--surface-alt)] hover:text-[var(--danger)] cursor-pointer"
                        >
                          <RotateCcw className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>

                    {labTrace && (
                      <div className="mt-1 text-[11.5px] text-[var(--muted)]">
                        <span className="lab-mk ok mr-1.5 align-[1px]" />
                        {labTrace}
                      </div>
                    )}

                    {activeActionMsgId === msg.id && (
                      <div
                        onClick={(e) => e.stopPropagation()}
                        className="mt-1.5 flex md:hidden items-center gap-1 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-1 text-xs shadow-md"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            setQuoteMsg(msg)
                            setActiveActionMsgId(null)
                            textareaRef.current?.focus()
                          }}
                          className="inline-flex items-center gap-1 rounded-lg px-3 py-2 font-medium text-[var(--text-secondary)] active:bg-[var(--surface-alt)] cursor-pointer"
                        >
                          <CornerUpLeft className="h-3.5 w-3.5" /> 引用
                        </button>
                        {msg.content && (
                          <button
                            type="button"
                            onClick={() => {
                              handleCopyText(msg.content)
                              setActiveActionMsgId(null)
                            }}
                            className="inline-flex items-center gap-1 rounded-lg px-3 py-2 font-medium text-[var(--text-secondary)] active:bg-[var(--surface-alt)] cursor-pointer"
                          >
                            <Copy className="h-3.5 w-3.5" /> 复制
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            setActiveActionMsgId(null)
                            handleRecall(msg.id)
                          }}
                          className="inline-flex items-center gap-1 rounded-lg px-3 py-2 font-medium text-[var(--danger)] active:bg-[var(--danger-soft)] cursor-pointer"
                        >
                          <RotateCcw className="h-3.5 w-3.5" /> 撤回
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              )
            })}

            {(botTyping || typingUsers.length > 0) && (
              <div className="flex items-center gap-2 px-1 py-1 text-xs text-[var(--muted)]">
                <span className="inline-flex items-center gap-1.5 text-[12px] text-[var(--muted)]">
                  <Sparkles className="h-3.5 w-3.5 animate-pulse text-[var(--accent)]" />
                  {botTyping && (
                    <span className="font-medium text-[var(--text-secondary)]">
                      {botMember?.nickname || 'EdgeAgent'} {botTypingStep || '正在输入...'}
                    </span>
                  )}
                  {typingUsers.length > 0 && <span>{typingUsers.join('、')} 正在输入...</span>}
                </span>
              </div>
            )}
          </div>
        </div>

        {showScrollBottom && (
          <button
            type="button"
            onClick={scrollToBottomSmooth}
            className="absolute right-3 bottom-28 md:bottom-32 z-20 inline-flex items-center gap-1 rounded-full border border-[var(--border)] bg-[var(--surface)]/95 px-3 py-1.5 text-xs font-medium text-[var(--accent)] shadow-lg backdrop-blur cursor-pointer"
          >
            <ArrowDown className="h-3.5 w-3.5" /> 回到底部
          </button>
        )}

        {/* Composer */}
        <div className="relative border-t border-[var(--border)] bg-[var(--surface)] px-4 py-2">
          {quoteMsg && (
            <div className="mb-1.5 flex items-center justify-between rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-1.5 text-xs">
              <span className="truncate text-[var(--text-secondary)]">
                引用 <strong>{quoteMsg.sender_nickname}</strong>：{quoteMsg.content || '[图片]'}
              </span>
              <button
                type="button"
                aria-label="取消引用"
                onClick={() => setQuoteMsg(null)}
                className="ml-2 grid h-8 w-8 shrink-0 place-items-center rounded-lg text-[var(--muted)] hover:bg-[var(--surface)] hover:text-[var(--text)] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          )}

          {pendingMedia.length > 0 && (
            <div className="mb-1.5 flex flex-wrap gap-2">
              {pendingMedia.map((m) => (
                <div key={m.localId} className="relative">
                  <img src={m.url} alt="待发送图片" className="h-14 w-14 md:h-16 md:w-16 rounded-xl border border-[var(--border)] object-cover" />
                  <button
                    type="button"
                    aria-label="移除图片"
                    onClick={() => setPendingMedia((prev) => prev.filter((item) => item.localId !== m.localId))}
                    className="absolute -top-1.5 -right-1.5 grid h-5 w-5 place-items-center rounded-full bg-[var(--danger)] text-white cursor-pointer"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          {showMentionPopover && (
            <div className="absolute inset-x-2 bottom-full z-30 mb-2 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-2.5 shadow-xl md:inset-x-auto md:left-24 md:w-56">
              <div className="mb-1.5 flex items-center justify-between px-1.5 text-[11px] font-semibold text-[var(--muted)]">
                <span>选择 @ 提及对象</span>
                <button
                  type="button"
                  aria-label="关闭提及面板"
                  onClick={() => setShowMentionPopover(false)}
                  className="grid h-8 w-8 place-items-center rounded-lg hover:bg-[var(--surface-alt)] cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="grid grid-cols-2 gap-1 md:grid-cols-1">
                {members.map((m) => (
                  <button
                    key={m.username}
                    type="button"
                    onClick={() => insertMention(m)}
                    className="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs hover:bg-[var(--surface-alt)] active:bg-[var(--surface-hover)] cursor-pointer"
                  >
                    <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ backgroundColor: m.avatar_color }} />
                    <span className="truncate font-medium">{m.nickname}</span>
                    {m.is_bot && <span className="text-[10px] text-[var(--accent)]">[AI]</span>}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="flex items-center gap-2">
            <button
              type="button"
              title="上传图片（桌面端也可 Ctrl+V 粘贴截图）"
              onClick={() => fileInputRef.current?.click()}
              className="grid h-7 w-7 shrink-0 cursor-pointer place-items-center rounded-[4px] text-[var(--muted)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)]"
            >
              <ImagePlus className="h-4 w-4" />
            </button>
            <input ref={fileInputRef} type="file" accept="image/*" hidden onChange={(e) => handleUploadImage(e)} />
            <button
              type="button"
              title="@群成员或 EdgeAgent"
              onClick={() => setShowMentionPopover((v) => !v)}
              className="grid h-7 w-7 shrink-0 cursor-pointer place-items-center rounded-[4px] text-[var(--muted)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)]"
            >
              <AtSign className="h-4 w-4" />
            </button>
            {uploading && <span className="text-[11px] text-[var(--accent)]">上传中...</span>}
            <textarea
              ref={textareaRef}
              rows={1}
              value={text}
              onPaste={handlePaste}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                const isCoarseTouch = typeof window !== 'undefined' && window.matchMedia('(pointer: coarse)').matches
                if (!isCoarseTouch && e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  handleSend()
                }
              }}
              placeholder="发送到 研学小组 · 异步群聊，@EdgeAgent 提问或直接发送测试"
              className="h-[36px] min-h-[36px] max-h-[116px] flex-1 resize-none border-0 bg-transparent px-1 py-[7px] text-[13.5px] leading-snug text-[var(--text)] outline-none placeholder:text-[var(--faint)]"
            />
            <button
              type="button"
              disabled={sending || (!text.trim() && pendingMedia.length === 0)}
              onClick={() => handleSend()}
              className="inline-flex h-[30px] shrink-0 cursor-pointer items-center justify-center gap-1.5 self-center rounded-[4px] bg-[var(--accent)] px-4 text-[13px] font-medium text-white transition hover:bg-[var(--accent-hover)] disabled:opacity-55"
            >
              <span>发送</span>
            </button>
          </div>
        </div>
      </div>

      {/* Right Dual-Track Telemetry Drawer */}
      <aside className="flex w-[570px] max-w-[46vw] shrink-0 flex-col border-l border-[var(--border)] bg-[var(--surface)]">
        <div className="flex h-10 shrink-0 items-center gap-2.5 whitespace-nowrap border-b border-[var(--border)] px-4">
          <span className="text-[13px] font-semibold text-[var(--text)]">边云双轨监控台</span>
          <span className="text-[12px] text-[var(--muted)]">策略：{labStrategyLabel}</span>
          <span id="lab-timeline-controls" className="ml-auto" />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="grid grid-cols-4 border-b border-[var(--border)]">
            {(
              [
                ['话题版本 / 状态', `v${labTopicVersion}`, scheduler?.phase || 'idle', 'text-[var(--accent-text)]'],
                ['近端判别', labTelemetry.latestEdgeMs !== null ? `${labTelemetry.latestEdgeMs.toFixed(0)}` : '—', labTelemetry.latestEdgeMs !== null ? 'ms' : '', 'text-[var(--ok-text)]'],
                ['云端起草', labTelemetry.latestCloudMs !== null ? `${labTelemetry.latestCloudMs.toFixed(0)}` : '—', labTelemetry.latestCloudMs !== null ? 'ms' : '', 'text-[var(--text)]'],
                ['静默 / 取消 / 截断', `${labTelemetry.silentCount} / ${labTelemetry.cancelCount} / ${labTelemetry.gateBlockCount}`, '', 'text-[var(--warn-text)]'],
              ] as const
            ).map(([label, value, unit, cls], i) => (
              <div key={label} className={`px-4 pt-[7px] pb-2 ${i > 0 ? 'border-l border-[var(--line-soft)]' : ''}`}>
                <div className="text-[11.5px] text-[var(--muted)]">{label}</div>
                <div className={`lab-mono whitespace-nowrap text-[18px] leading-[23px] font-semibold ${cls}`}>
                  {value}
                  {unit && <small className="ml-[3px] text-[11.5px] font-normal text-[var(--muted)]">{unit}</small>}
                </div>
              </div>
            ))}
          </div>

          {labMotive && (() => {
            const top = labMotive
            const theta = botConfig?.open_floor_threshold
            const showTheta = top.turnMode === 'open_floor' && typeof theta === 'number'
            return (
              <div className="border-b border-[var(--border)] px-4 pt-2 pb-2.5">
                <div className="flex flex-wrap items-baseline gap-x-2.5 text-[12px] text-[var(--muted)]">
                  <span className="font-semibold text-[var(--text-secondary)]">最新四维动机</span>
                  <span className="min-w-0 break-all">
                    {top.sender ? `${top.sender} · ` : ''}
                    {fmtTime(top.ts)}
                  </span>
                  <span className="ml-auto whitespace-nowrap">
                    综合 <span className="lab-mono text-[var(--text)]">{top.overall.toFixed(2)}</span>
                    {showTheta && (
                      <>
                        {' '}
                        {top.overall >= (theta as number) ? '≥' : '<'} θ <span className="lab-mono">{(theta as number).toFixed(2)}</span>
                      </>
                    )}{' '}
                    →{' '}
                    <span className={`font-semibold ${top.selected ? 'text-[var(--ok-text)]' : 'text-[var(--muted)]'}`}>
                      {top.selected ? '开口' : '潜水'}
                    </span>
                  </span>
                </div>
                {top.scores && (
                  <div className="mt-[5px] grid grid-cols-4 gap-[18px]">
                    {(
                      [
                        ['相关', top.scores.relevance],
                        ['缺口', top.scores.info_gap],
                        ['紧迫', top.scores.urgency],
                        ['平衡', top.scores.balance],
                      ] as const
                    ).map(([label, val]) => (
                      <div key={label}>
                        <div className="flex justify-between text-[12px] text-[var(--text-secondary)]">
                          <span>{label}</span>
                          <span className="lab-mono text-[var(--text)]">{val.toFixed(2)}</span>
                        </div>
                        <div className="relative mt-[5px] h-[3px] bg-[#e5eaf1]">
                          <div className="absolute inset-y-0 left-0 bg-[var(--accent)]" style={{ width: `${Math.min(100, Math.max(0, val * 100))}%` }} />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )
          })()}

          <DualTrackTimeline
            traces={traces}
            scheduler={scheduler}
            botTyping={botTyping}
            botTypingStep={botTypingStep}
            compact={true}
            labMode
            labControlsSlotId="lab-timeline-controls"
          />
        </div>
        <div className="flex shrink-0 items-center gap-4 whitespace-nowrap border-t border-[var(--border)] px-4 py-[7px] text-[11.5px] text-[var(--muted)]">
          <span><span className="lab-mk ok mr-1.5" />放行 / 达标</span>
          <span><span className="lab-mk accent mr-1.5" />起草 / 发出</span>
          <span><span className="lab-mk warn mr-1.5" />更正重写</span>
          <span><span className="lab-mk danger mr-1.5" />取消 / 拦截</span>
          <span className="ml-auto">点击轨迹行展开 JSON</span>
        </div>
      </aside>

      {/* Fullscreen Image Lightbox */}
      {lightboxMedia && (
        <div
          onClick={() => setLightboxMedia(null)}
          className="fixed inset-0 z-50 flex flex-col items-center justify-center gap-4 bg-black/85 p-4"
        >
          <button
            type="button"
            aria-label="关闭大图预览"
            onClick={() => setLightboxMedia(null)}
            className="absolute top-4 right-4 grid h-10 w-10 place-items-center rounded-full bg-white/15 text-white hover:bg-white/25 cursor-pointer"
          >
            <X className="h-5 w-5" />
          </button>
          <img
            src={`/api/media/${lightboxMedia.sha256}`}
            alt={lightboxMedia.summary || '大图预览'}
            onClick={(e) => e.stopPropagation()}
            className="max-h-[75dvh] max-w-full rounded-xl object-contain"
          />
        </div>
      )}
    </div>
  )
}
