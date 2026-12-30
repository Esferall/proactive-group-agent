export interface UserInfo {
  id: number
  username: string
  nickname: string
  avatar_color: string
  role: string
  is_active: number | boolean
  created_at?: number
  last_seen_at?: number
  online?: boolean
}

export interface RosterMember {
  id: number
  username: string
  nickname: string
  avatar_color: string
  is_bot: boolean
  online: boolean
  status_text?: string
  last_seen_at?: number
}

export interface MediaItem {
  sha256: string
  mime_type: string
  width: number
  height: number
  summary: string
  url: string
}

export interface MentionItem {
  username: string
  nickname: string
  is_bot?: boolean
}

export interface QuotePreview {
  id?: number
  sender_id?: string
  sender_type?: string
  sender_nickname?: string
  content?: string
  recalled?: boolean
}

export interface ChatMessage {
  id: number
  room_id: string
  sender_type: 'user' | 'bot' | 'system'
  sender_id: string
  sender_nickname: string
  avatar_color: string
  content: string
  quote_msg_id: number | null
  quote_preview: QuotePreview
  mentions: MentionItem[]
  media: MediaItem[]
  recalled: boolean
  clear_context_marker: boolean
  topic_version: number
  task_id: string
  created_at: number
}

export interface ThoughtEntry {
  ts: number
  trigger: string
  sender: string
  turn_mode: string
  scores: { relevance: number; info_gap: number; urgency: number; balance: number }
  overall: number
  selected: boolean
}

export interface SchedulerState {
  room_id: string
  phase: string
  topic_version: number
  active_task_id: string
  pending_count: number
  window_remaining_s: number
  in_merge_window: boolean
  in_flight_summary: string
  reservoir: ThoughtEntry[]
}

export interface TraceItem {
  id: number
  room_id: string
  stage: string
  action: string
  summary: string
  latency_ms: number | null
  topic_version: number
  task_id: string
  detail: Record<string, unknown>
  created_at: number
}

export interface BotConfig {
  bot_username: string
  bot_nickname: string
  bot_avatar_color: string
  persona_prompt: string
  decision_model: string
  generation_model: string
  fallback_generation_model: string
  debounce_mode: string
  open_floor_threshold: number
  interject_threshold: number
  sys1_random_prob: number
  enable_proactive_thoughts: boolean
  scheduling_strategy: string
  decision_mode: string
  mutation_threshold: number
  merge_window_seconds: number
  max_wait_seconds: number
  splitter_enable: boolean
  max_split_bubbles: number
  typing_speed_cps: number
  quote_frequency: string
  pass_images_to_model: boolean
}

/**
 * Auth relies on HttpOnly SameSite=Lax session cookie (pga_session) + X-Requested-With CSRF header,
 * keeping long-lived session credentials out of localStorage and WebSocket URLs.
 */
export async function apiRequest<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {})
  headers.set('X-Requested-With', 'PGA-Web')
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  const resp = await fetch(path, {
    ...init,
    headers,
    credentials: 'same-origin',
  })
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    throw new Error(data?.detail || `HTTP ${resp.status}`)
  }
  return data as T
}

export async function uploadImageFile(file: File, opts: { summary?: string } = {}): Promise<MediaItem> {
  const fd = new FormData()
  fd.append('file', file)
  fd.append('summary', opts.summary || '')
  const res = await apiRequest<{ ok: boolean; media: MediaItem }>('/api/media/upload', {
    method: 'POST',
    body: fd,
  })
  return res.media
}

export function fmtTime(ts?: number | null): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return d.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function fmtDateTime(ts?: number | null): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return d.toLocaleString('zh-CN', { hour12: false })
}
