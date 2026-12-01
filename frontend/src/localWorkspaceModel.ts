export type LocalWorkspaceRecord = {
  id: string; name: string; path?: string; root?: string; exists?: boolean; accessible?: boolean; available?: boolean;
  exclude_patterns?: string[]; created_at?: string; updated_at?: string; last_opened_at?: string;
  git?: boolean | Record<string, unknown>; exclusions?: string[];
}
export type LocalEntry = { path: string; name?: string; type?: string; kind?: string; is_dir?: boolean; size?: number; excluded?: boolean; reason?: string }
export type LocalPage = { entries?: LocalEntry[]; matches?: LocalMatch[]; offset?: number; limit?: number; total?: number; truncated?: boolean; has_more?: boolean; next_offset?: number | null; next_cursor?: number | null; path?: string; exclusions?: string[]; internal_exclusions?: string[]; skipped?: unknown[] }
export type LocalMatch = { path: string; line?: number; line_number?: number; text?: string; content?: string }
export type LocalFile = { path: string; content?: string; lines?: unknown[]; start_line?: number; start_column?: number; end_line?: number; total_lines?: number; next_start_line?: number | null; next_start_column?: number | null; truncated?: boolean; has_more?: boolean; binary?: boolean; encoding?: string; sha256?: string }
export type LocalEvent = { id?: number | string; type: string; message?: string; timestamp?: string; created_at?: string; agent_id?: string; task_id?: string; data?: unknown }
export type LocalTask = { id: string; title?: string; name?: string; instruction?: string; status?: string; agent_id?: string; depends_on?: string[]; read_paths?: string[]; write_paths?: string[]; files?: string[]; result?: unknown; summary?: string; waiting_reason?: string; [key: string]: unknown }
export type LocalDiffChange = { path: string; old_path?: string; kind?: string; status?: string; diff?: string; binary?: boolean; before_sha256?: string; after_sha256?: string }
export type LocalDiff = { files?: LocalDiffChange[]; unified_diff?: string; changes?: LocalDiffChange[]; fingerprint?: string; [key: string]: unknown }
export type LocalRun = { id: string; workspace_id: string; requirement: string; status: string; summary?: string; error?: string; created_at?: string; updated_at?: string; candidate_path?: string; events?: LocalEvent[]; tasks?: LocalTask[]; commands?: Record<string, unknown>[]; diff?: LocalDiff; applied?: boolean; allow_commands?: boolean; pending_command?: Record<string, unknown>; model_usage?: unknown; usage?: unknown; [key: string]: unknown }

export const localStatus: Record<string, string> = {
  queued: '等待开始', running: '正在开发', waiting_permission: '等待命令许可', needs_review: '等待审查',
  stopped: '已停止', interrupted: '执行中断', blocked: '执行受阻', failed: '执行失败', applied: '已应用',
  succeeded: '已完成', pending: '等待派发', waiting: '等待依赖', completed: '已完成', cancelled: '已取消',
  stopping: '正在停止并结算', superseded: '已调整任务',
}
export const localEventNames: Record<string, string> = {
  created: '建立工单', status: '状态', dispatch: '派发任务', task_result: '任务回执', tool: '工具动作',
  tool_started: '开始工具调用', tool_result: '工具结果', model_request: '模型请求', model_response: '模型结算',
  model_send_started: '开始发送', model_send_finished: '发送结束', file_change: '文件修改', change: '文件修改',
  command_started: '开始命令', command_result: '命令回执', command: '命令执行', apply: '应用结果',
  message: '用户补充', user_message: '用户补充', stopped: '停止', error: '错误', plan: '主 Agent 分工',
  waiting: '等待', interrupted: '中断', resumed: '继续执行',
  plan_revision: '调整分工', schedule_decision: '调度决定', stop_requested: '停止请求',
}
export const localObject = (value: unknown): Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
export const localArray = <T,>(value: unknown, key?: string): T[] => Array.isArray(value) ? value as T[] : key && Array.isArray(localObject(value)[key]) ? localObject(value)[key] as T[] : []
export const localPrint = (value: unknown): string => typeof value === 'string' ? value : value == null ? '' : JSON.stringify(value, null, 2)
export const localActive = (status: string) => ['queued', 'running', 'stopping'].includes(status)
export function localCommandOutcome(receipt: Record<string, unknown>): string {
  const exit = receipt.exit_code ?? receipt.returncode
  if (receipt.status === 'timed_out') return '命令超时，未验证通过'
  if (receipt.status === 'interrupted') return '命令中断，未验证通过'
  if (receipt.status === 'running') return '命令执行中'
  if (receipt.status === 'failed') return `命令失败${exit != null ? `，退出码 ${String(exit)}` : ''}`
  if (receipt.status === 'passed' && exit === 0) return receipt.verification_eligible === false ? '命令已退出，候选已改变，需重新验证' : '命令正常退出'
  return exit != null ? `退出码 ${String(exit)}，验收状态未确认` : '退出状态未记录'
}
export const localDate = (value?: string) => value && Number.isFinite(new Date(value).getTime()) ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '时间未记录'
export function localRunValue(value: unknown): LocalRun {
  const result = localObject(value), run = localObject(result.run)
  return (run.id ? { ...run, ...Object.fromEntries(Object.entries(result).filter(([key]) => key !== 'run')) } : result) as LocalRun
}
export function localFileContent(file: LocalFile): string {
  if (typeof file.content === 'string') return file.content
  return (file.lines || []).map(line => typeof line === 'string' ? line : String(localObject(line).text ?? localObject(line).content ?? '')).join('\n')
}
export function parseLocalCommand(value: string): string[] {
  let parsed: unknown
  try { parsed = JSON.parse(value) } catch { throw new Error('命令请填写 JSON 参数数组，例如 ["python", "-m", "unittest", "discover"]。') }
  if (!Array.isArray(parsed) || !parsed.length || parsed.some(part => typeof part !== 'string' || !part || part.includes('\0'))) throw new Error('命令必须是非空字符串参数数组。')
  return parsed as string[]
}
