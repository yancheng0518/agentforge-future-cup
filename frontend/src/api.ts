export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers },
    signal: init?.signal ?? AbortSignal.timeout(20000),
  })
  const isJson = response.headers.get('content-type')?.includes('application/json')
  if (!response.ok) {
    const body = isJson ? await response.json().catch(() => null) : null
    const detail = body?.detail ?? body?.message ?? `请求失败 (${response.status})`
    throw new ApiError(response.status, typeof detail === 'string' ? detail : JSON.stringify(detail))
  }
  if (!isJson) throw new Error('无法连接后端，请确认 FastAPI 已在 8000 端口启动。')
  return await response.json() as T
}

export function post<T>(path: string, body: unknown = {}) {
  return api<T>(path, { method: 'POST', body: JSON.stringify(body) })
}
