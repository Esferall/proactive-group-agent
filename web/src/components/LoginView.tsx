import React, { useState } from 'react'
import { Lock, Moon, Sun, User } from 'lucide-react'
import { apiRequest, type UserInfo } from '../lib/api'

export function LoginView({
  theme,
  onToggleTheme,
  onLoggedIn,
}: {
  theme: 'light' | 'dark'
  onToggleTheme: () => void
  onLoggedIn: (user: UserInfo) => void
}) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!username.trim() || !password) {
      setError('请输入登录账号与密码')
      return
    }
    setLoading(true)
    setError('')
    try {
      const res = await apiRequest<{ ok: boolean; token: string; user: UserInfo }>('/api/auth/login', {
        method: 'POST',
        body: JSON.stringify({ username: username.trim(), password }),
      })
      onLoggedIn(res.user)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="relative flex min-h-[100dvh] items-center justify-center bg-[var(--bg)] px-4 py-6 text-[var(--text)]">
      <button
        type="button"
        onClick={onToggleTheme}
        title="切换浅色/深色主题"
        className="absolute top-4 right-4 grid h-10 w-10 place-items-center rounded-xl border border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:border-[var(--accent)] cursor-pointer"
      >
        {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
      </button>

      <div className="w-full max-w-md rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 sm:p-7 shadow-sm">
        <div className="mb-6 flex items-center gap-3.5">
          <div className="grid h-11 w-11 shrink-0 place-items-center rounded-xl bg-[var(--accent)] text-sm font-semibold text-white">
            Lab
          </div>
          <div>
            <h1 className="text-lg font-semibold text-[var(--text)]">研学小组 · 异步群聊观测台</h1>
            <p className="text-xs text-[var(--muted)]">多人实时群聊 · 在途回复三阶段调度系统</p>
          </div>
        </div>

        <form onSubmit={handleSubmit} className="flex flex-col gap-4">
          <div>
            <label className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]">登录账号</label>
            <div className="relative">
              <User className="pointer-events-none absolute top-3 left-3 h-4 w-4 text-[var(--muted)]" />
              <input
                type="text"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="例如 admin 或 user1 ~ user4"
                className="w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] py-2.5 pr-3 pl-9 text-[16px] md:text-sm text-[var(--text)] outline-none focus:border-[var(--accent)]"
              />
            </div>
          </div>

          <div>
            <label className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]">登录密码</label>
            <div className="relative">
              <Lock className="pointer-events-none absolute top-3 left-3 h-4 w-4 text-[var(--muted)]" />
              <input
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="输入账号密码"
                className="w-full rounded-xl border border-[var(--border)] bg-[var(--bg)] py-2.5 pr-3 pl-9 text-[16px] md:text-sm text-[var(--text)] outline-none focus:border-[var(--accent)]"
              />
            </div>
          </div>

          {error && (
            <div className="rounded-xl border border-[var(--danger)]/30 bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={loading}
            className="mt-1 h-11 rounded-xl bg-[var(--accent)] text-sm font-medium text-white transition hover:bg-[var(--accent-hover)] disabled:opacity-50 cursor-pointer"
          >
            {loading ? '正在登录...' : '进入群聊与控制台'}
          </button>
        </form>

        <div className="mt-5 border-t border-[var(--border)] pt-4 text-[11px] leading-relaxed text-[var(--muted)]">
          支持多人多端同时在线。登录后可在右上角点击个人头像修改自己的群内昵称、头像配色及密码。
        </div>
      </div>
    </div>
  )
}
