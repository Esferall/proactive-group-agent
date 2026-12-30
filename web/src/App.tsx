import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Cpu, LogOut, MessageSquare, Sliders, UserCheck, X } from 'lucide-react'
import {
  apiRequest,
  type BotConfig,
  type ChatMessage,
  type RosterMember,
  type SchedulerState,
  type TraceItem,
  type UserInfo,
} from './lib/api'
import { LoginView } from './components/LoginView'
import { ChatRoomView } from './components/ChatRoomView'
import { ConsoleView } from './components/ConsoleView'

function mergeMessages(existing: ChatMessage[], incoming: ChatMessage[], recalledIds: number[] = []): ChatMessage[] {
  const recalledSet = new Set<number>(recalledIds)
  for (const m of existing) {
    if (m.recalled) recalledSet.add(m.id)
    if (m.quote_preview?.recalled && m.quote_preview.id) recalledSet.add(m.quote_preview.id)
  }
  for (const m of incoming) {
    if (m.recalled) recalledSet.add(m.id)
  }

  const byId = new Map<number, ChatMessage>()
  for (const m of existing) byId.set(m.id, m)
  for (const m of incoming) {
    const prev = byId.get(m.id)
    if (prev?.recalled && !m.recalled) continue
    byId.set(m.id, m)
  }

  return Array.from(byId.values())
    .map((m) => {
      if (recalledSet.has(m.id) && !m.recalled) {
        return { ...m, recalled: true, content: '', media: [], mentions: [] }
      }
      const qid = m.quote_msg_id || m.quote_preview?.id
      if (qid && recalledSet.has(qid) && m.quote_preview && !m.quote_preview.recalled) {
        return { ...m, quote_preview: { ...m.quote_preview, content: '', recalled: true } }
      }
      return m
    })
    .sort((a, b) => a.id - b.id)
}

export function App() {
  const [user, setUser] = useState<UserInfo | null>(null)
  const [booting, setBooting] = useState(true)
  const [workspace, setWorkspace] = useState<'chat' | 'console'>('chat')

  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [members, setMembers] = useState<RosterMember[]>([])
  const [scheduler, setScheduler] = useState<SchedulerState | null>(null)
  const [traces, setTraces] = useState<TraceItem[]>([])
  const [botConfig, setBotConfig] = useState<BotConfig | null>(null)
  const [models, setModels] = useState<{ id: string; label: string }[]>([])
  const [apiKeyConfigured, setApiKeyConfigured] = useState(false)
  const [wsConnected, setWsConnected] = useState(false)
  const [activeBotTypingTask, setActiveBotTypingTask] = useState<string>('')
  const [botTypingStep, setBotTypingStep] = useState<string>('')
  const [typingUsers, setTypingUsers] = useState<string[]>([])

  const [profileOpen, setProfileOpen] = useState(false)
  const [editNick, setEditNick] = useState('')
  const [editColor, setEditColor] = useState('#2563eb')
  const [editPwd, setEditPwd] = useState('')
  const [toast, setToast] = useState<{ msg: string; kind: 'ok' | 'err' } | null>(null)

  const wsRef = useRef<WebSocket | null>(null)
  const syncedCursorRef = useRef<number>(0)
  const recalledSetRef = useRef<Set<number>>(new Set())

  useEffect(() => {
    document.documentElement.classList.remove('dark')
    document.documentElement.classList.add('lab-mode')
  }, [])

  const showToast = useCallback((msg: string, kind: 'ok' | 'err' = 'ok') => {
    setToast({ msg, kind })
    setTimeout(() => setToast((prev) => (prev?.msg === msg ? null : prev)), 3200)
  }, [])

  const syncCatchupTimerRef = useRef<number | undefined>(undefined)
  const syncAliveRef = useRef<boolean>(false)
  const syncInFlightRef = useRef<boolean>(false)
  const syncPendingRerunRef = useRef<boolean>(false)
  const auxEpochRef = useRef<number>(0)
  const configSeqRef = useRef<number>(0)
  const inFlightConfigPutsRef = useRef<number>(0)
  const configPutChainRef = useRef<Promise<void>>(Promise.resolve())

  const refreshAuxPanelState = useCallback(async () => {
    const myTraceEpoch = ++auxEpochRef.current
    const myCfgSeq = ++configSeqRef.current
    const [cfgRes, traceRes] = await Promise.allSettled([
      apiRequest('/api/config/bot'),
      apiRequest('/api/monitor/traces?limit=80'),
    ])
    if (!syncAliveRef.current) return
    if (cfgRes.status === 'fulfilled') {
      if (configSeqRef.current === myCfgSeq && inFlightConfigPutsRef.current === 0) {
        setBotConfig(cfgRes.value.config || null)
        setModels(cfgRes.value.models || [])
        setApiKeyConfigured(Boolean(cfgRes.value.api_key_configured))
      } else {
        setModels((prev) => (prev.length > 0 ? prev : cfgRes.value.models || []))
      }
    }
    if (traceRes.status === 'fulfilled' && auxEpochRef.current === myTraceEpoch) {
      setTraces((prev) => {
        const map = new Map<number, TraceItem>()
        for (const t of [...(traceRes.value.items || []), ...prev]) map.set(t.id, t)
        return Array.from(map.values())
          .sort((a, b) => b.id - a.id)
          .slice(0, 120)
      })
    }
  }, [])

  const syncRoomState = useCallback(
    async (fullReload = false) => {
      if (!syncAliveRef.current) return
      if (fullReload) {
        syncedCursorRef.current = 0
        recalledSetRef.current.clear()
      }
      if (syncInFlightRef.current) {
        syncPendingRerunRef.current = true
        return
      }
      syncInFlightRef.current = true
      try {
        while (syncAliveRef.current) {
          syncPendingRerunRef.current = false
          const afterId = syncedCursorRef.current
          const msgUrl = afterId > 0 ? `/api/rooms/main/messages?after_id=${afterId}&limit=300` : '/api/rooms/main/messages?limit=150'
          const msgRes = await apiRequest(msgUrl)
          if (!syncAliveRef.current) return

          const incoming: ChatMessage[] = msgRes.messages || []
          const serverRecalled: number[] = msgRes.recalled_ids || []
          for (const rid of serverRecalled) recalledSetRef.current.add(rid)
          if (incoming.length > 0) {
            const pageMax = Math.max(...incoming.map((m) => m.id))
            if (pageMax > syncedCursorRef.current) syncedCursorRef.current = pageMax
          }
          const recalledArr = Array.from(recalledSetRef.current)
          setMessages((prev) => mergeMessages(prev, incoming, recalledArr))
          setMembers(msgRes.members || [])
          setScheduler(msgRes.scheduler || null)

          if (afterId > 0 && incoming.length >= 300) continue
          if (syncPendingRerunRef.current) continue
          break
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err)
        if (msg.includes('登录') || msg.includes('401')) {
          setUser(null)
        }
      } finally {
        syncInFlightRef.current = false
      }
      void refreshAuxPanelState()
    },
    [refreshAuxPanelState],
  )

  useEffect(() => {
    apiRequest<{ ok: boolean; user: UserInfo }>('/api/auth/me')
      .then((res) => setUser(res.user))
      .catch(() => setUser(null))
      .finally(() => setBooting(false))
  }, [])

  useEffect(() => {
    if (!user) return
    syncAliveRef.current = true
    syncedCursorRef.current = 0
    recalledSetRef.current.clear()
    let alive = true
    let retryTimer: number | undefined
    let pingTimer: number | undefined

    syncRoomState(true)

    const connect = () => {
      if (!alive) return
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const ws = new WebSocket(`${proto}//${window.location.host}/api/ws?room_id=main`)
      wsRef.current = ws

      ws.onopen = () => {
        if (!alive) return
        setWsConnected(true)
        syncRoomState(false)
        pingTimer = window.setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'ping' }))
          }
        }, 25000)
      }

      ws.onmessage = (ev) => {
        try {
          const data = JSON.parse(ev.data)
          if (data.type === 'message' && data.message) {
            const incoming: ChatMessage = data.message
            setMessages((prev) => mergeMessages(prev, [incoming], Array.from(recalledSetRef.current)))
            if (incoming.id > syncedCursorRef.current) syncedCursorRef.current = incoming.id
          } else if (data.type === 'message_recalled' && data.message) {
            const recMsg: ChatMessage = data.message
            recalledSetRef.current.add(recMsg.id)
            setMessages((prev) => mergeMessages(prev, [recMsg], Array.from(recalledSetRef.current)))
          } else if (data.type === 'presence' && data.members) {
            setMembers(data.members)
          } else if (data.type === 'scheduler_state' && data.state) {
            setScheduler(data.state)
          } else if (data.type === 'trace' && data.trace) {
            setTraces((prev) => [data.trace, ...prev.filter((t) => t.id !== data.trace.id)].slice(0, 120))
          } else if (data.type === 'bot_typing') {
            if (data.typing) {
              setActiveBotTypingTask(data.task_id || 'active')
              setBotTypingStep(data.step || '正在组织回复...')
            } else {
              setActiveBotTypingTask((cur) => (!data.task_id || cur === data.task_id ? '' : cur))
              setBotTypingStep('')
            }
          } else if (data.type === 'user_typing' && data.username !== user.username) {
            setTypingUsers((prev) => {
              const s = new Set(prev)
              if (data.typing) s.add(data.nickname)
              else s.delete(data.nickname)
              return Array.from(s)
            })
          }
        } catch {
          // ignore malformed event
        }
      }

      ws.onclose = (ev) => {
        setWsConnected(false)
        if (pingTimer) window.clearInterval(pingTimer)
        if (ev.code === 4401) {
          setUser(null)
          return
        }
        if (alive) retryTimer = window.setTimeout(connect, 2500)
      }
    }

    connect()

    const handleResumeSync = () => {
      if (!alive || document.visibilityState === 'hidden') return
      if (syncCatchupTimerRef.current) window.clearTimeout(syncCatchupTimerRef.current)
      syncCatchupTimerRef.current = window.setTimeout(() => {
        if (alive) syncRoomState(false)
      }, 250)
    }
    window.addEventListener('focus', handleResumeSync)
    window.addEventListener('online', handleResumeSync)
    document.addEventListener('visibilitychange', handleResumeSync)

    return () => {
      alive = false
      syncAliveRef.current = false
      if (retryTimer) window.clearTimeout(retryTimer)
      if (pingTimer) window.clearInterval(pingTimer)
      if (syncCatchupTimerRef.current) window.clearTimeout(syncCatchupTimerRef.current)
      window.removeEventListener('focus', handleResumeSync)
      window.removeEventListener('online', handleResumeSync)
      document.removeEventListener('visibilitychange', handleResumeSync)
      wsRef.current?.close()
    }
  }, [user, syncRoomState])

  const handleUpdateBotConfig = useCallback(
    async (patch: Partial<BotConfig>) => {
      inFlightConfigPutsRef.current += 1
      const reqSeq = ++configSeqRef.current
      const run = configPutChainRef.current.then(async () => {
        try {
          const res = await apiRequest('/api/config/bot', {
            method: 'PUT',
            body: JSON.stringify(patch),
          })
          if (syncAliveRef.current && configSeqRef.current === reqSeq) {
            setBotConfig(res.config)
          }
          showToast('调度参数已热更新生效')
        } catch (err) {
          showToast(err instanceof Error ? err.message : String(err), 'err')
        } finally {
          inFlightConfigPutsRef.current = Math.max(0, inFlightConfigPutsRef.current - 1)
        }
      })
      configPutChainRef.current = run.catch(() => undefined)
      return run
    },
    [showToast],
  )

  const handleReloadTraces = async (stage = '') => {
    const qs = stage ? `?stage=${encodeURIComponent(stage)}&limit=100` : '?limit=100'
    const res = await apiRequest(`/api/monitor/traces${qs}`)
    setTraces(res.items || [])
  }

  const handleLogout = async () => {
    try {
      await apiRequest('/api/auth/logout', { method: 'POST' })
    } catch {
      // ignore
    }
    syncAliveRef.current = false
    syncedCursorRef.current = 0
    recalledSetRef.current.clear()
    wsRef.current?.close()
    setMessages([])
    setTraces([])
    setUser(null)
  }

  if (booting) {
    return <div className="grid min-h-screen place-items-center bg-[var(--bg)] text-sm text-[var(--muted)]">正在加载...</div>
  }

  if (!user) {
    return <LoginView theme="light" onToggleTheme={() => undefined} onLoggedIn={(u) => setUser(u)} />
  }

  return (
    <div className="flex h-[100dvh] flex-col overflow-hidden bg-[var(--bg)] text-[var(--text)]">
      <header className="sticky top-0 z-30 flex h-[50px] shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--surface)] px-4">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="grid h-7 w-7 shrink-0 place-items-center rounded-[6px] bg-[var(--accent)] text-white">
            <Cpu className="h-[15px] w-[15px]" />
          </span>
          <span className="truncate text-[14px] font-semibold tracking-[-0.01em] text-[var(--text)]">
            Proactive Group Agent
          </span>
          <span className="hidden text-[12px] text-[var(--muted)] lg:inline">· 在途回复三阶段选择性调度</span>
        </div>

        <nav className="flex shrink-0 items-center rounded-[8px] border border-[var(--border)] bg-[var(--surface-alt)] p-[2px]">
          <button
            type="button"
            onClick={() => setWorkspace('chat')}
            className={`inline-flex items-center gap-1.5 rounded-[6px] px-3.5 py-1 text-[13px] transition cursor-pointer ${
              workspace === 'chat'
                ? 'bg-[var(--surface)] font-semibold text-[var(--text)] shadow-[0_1px_2px_rgba(15,23,42,.08)]'
                : 'text-[var(--text-secondary)] hover:text-[var(--text)]'
            }`}
          >
            <MessageSquare className="h-3.5 w-3.5" />
            <span>实时群聊</span>
          </button>
          <button
            type="button"
            onClick={() => setWorkspace('console')}
            className={`inline-flex items-center gap-1.5 rounded-[6px] px-3.5 py-1 text-[13px] transition cursor-pointer ${
              workspace === 'console'
                ? 'bg-[var(--surface)] font-semibold text-[var(--text)] shadow-[0_1px_2px_rgba(15,23,42,.08)]'
                : 'text-[var(--text-secondary)] hover:text-[var(--text)]'
            }`}
          >
            <Sliders className="h-3.5 w-3.5" />
            <span>调试与评测控制台</span>
          </button>
        </nav>

        <div className="flex shrink-0 items-center gap-2 text-[12px] text-[var(--text-secondary)]">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-[3px] font-medium ${
              wsConnected
                ? 'border-[var(--ok-border)] bg-[var(--ok-soft)] text-[var(--ok-text)]'
                : 'border-[var(--warn-border)] bg-[var(--warn-soft)] text-[var(--warn-text)]'
            }`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${wsConnected ? 'bg-[var(--ok)]' : 'bg-[var(--warn)] animate-pulse'}`} />
            {wsConnected ? '实时流已连接' : '重连中'}
          </span>
          <span className="hidden rounded-[6px] border border-[var(--border)] bg-[var(--surface-alt)] px-2 py-[3px] font-mono text-[11.5px] text-[var(--text-secondary)] xl:inline">
            {botConfig?.decision_model || 'gemini-decision-1'} ∥ {botConfig?.generation_model || 'gemini-4-hydrogen'}
          </span>
          <button
            type="button"
            onClick={() => {
              setEditNick(user.nickname)
              setEditColor(user.avatar_color)
              setEditPwd('')
              setProfileOpen(true)
            }}
            title="修改个人群昵称、头像颜色或密码"
            className="inline-flex items-center gap-1.5 rounded-[6px] border border-[var(--border)] bg-[var(--surface-alt)] px-2 py-[3px] text-[12px] text-[var(--text)] hover:border-[var(--accent)] cursor-pointer"
          >
            <span
              className="grid h-4 w-4 shrink-0 place-items-center rounded text-[10px] font-bold text-white"
              style={{ backgroundColor: user.avatar_color }}
            >
              {user.nickname.slice(0, 1)}
            </span>
            <span className="hidden max-w-[4.5rem] truncate sm:inline">{user.nickname}</span>
          </button>
          <button
            type="button"
            aria-label="退出登录"
            onClick={handleLogout}
            title="退出登录"
            className="grid h-7 w-7 place-items-center rounded-[6px] border border-[var(--border)] bg-[var(--surface-alt)] text-[var(--text-secondary)] hover:border-[var(--danger)] hover:text-[var(--danger)] cursor-pointer"
          >
            <LogOut className="h-3.5 w-3.5" />
          </button>
        </div>
      </header>

      <div className="min-h-0 flex-1 overflow-hidden">
        {workspace === 'chat' ? (
          <ChatRoomView
            currentUser={user}
            messages={messages}
            members={members}
            scheduler={scheduler}
            traces={traces}
            botConfig={botConfig}
            botTyping={Boolean(activeBotTypingTask)}
            botTypingStep={botTypingStep}
            typingUsers={typingUsers}
            onUpdateBotConfig={handleUpdateBotConfig}
            showToast={showToast}
          />
        ) : (
          <ConsoleView
            traces={traces}
            botConfig={botConfig}
            models={models}
            apiKeyConfigured={apiKeyConfigured}
            onReloadTraces={handleReloadTraces}
            onSaveBotConfig={handleUpdateBotConfig}
            showToast={showToast}
          />
        )}
      </div>

      {profileOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-sm rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 text-xs">
            <div className="mb-4 flex items-center justify-between">
              <span className="flex items-center gap-1.5 text-sm font-semibold">
                <UserCheck className="h-4 w-4 text-[var(--accent)]" /> 个人资料修改 (@{user.username})
              </span>
              <button type="button" onClick={() => setProfileOpen(false)} className="text-[var(--muted)] cursor-pointer">
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="space-y-3">
              <div>
                <label className="mb-1 block text-[var(--text-secondary)]">群内显示昵称</label>
                <input
                  value={editNick}
                  onChange={(e) => setEditNick(e.target.value)}
                  className="w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2.5 text-[16px] md:text-xs"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--text-secondary)]">头像配色</label>
                <input
                  type="color"
                  value={editColor}
                  onChange={(e) => setEditColor(e.target.value)}
                  className="h-10 w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] p-1 cursor-pointer"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--text-secondary)]">修改登录密码（留空则不修改，至少 8 位且含字母+数字）</label>
                <input
                  type="password"
                  value={editPwd}
                  onChange={(e) => setEditPwd(e.target.value)}
                  placeholder="输入新密码..."
                  className="w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2.5 text-[16px] md:text-xs"
                />
              </div>
              <button
                type="button"
                onClick={async () => {
                  try {
                    const res = await apiRequest<{ ok: boolean; user: UserInfo }>('/api/auth/profile', {
                      method: 'PATCH',
                      body: JSON.stringify({
                        nickname: editNick,
                        avatar_color: editColor,
                        password: editPwd || undefined,
                      }),
                    })
                    setUser(res.user)
                    setProfileOpen(false)
                    showToast('个人资料已更新')
                  } catch (err) {
                    showToast(err instanceof Error ? err.message : String(err), 'err')
                  }
                }}
                className="h-10 w-full rounded-xl bg-[var(--accent)] text-sm md:text-xs font-medium text-white cursor-pointer"
              >
                保存修改
              </button>
            </div>
          </div>
        </div>
      )}

      {toast && (
        <div
          className={`fixed left-1/2 top-14 -translate-x-1/2 md:top-auto md:left-auto md:translate-x-0 md:right-5 md:bottom-5 z-50 max-w-[90vw] rounded-xl px-4 py-2.5 text-xs font-medium text-white shadow-lg ${
            toast.kind === 'err' ? 'bg-[var(--danger)]' : 'bg-slate-800'
          }`}
        >
          {toast.msg}
        </div>
      )}
    </div>
  )
}
