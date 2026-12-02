import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { api, ApiError, post } from './api'
import { localActive, localArray, localCommandOutcome, localDate, localEventNames, localFileContent, localObject, localPrint, localRunValue, localStatus, parseLocalCommand } from './localWorkspaceModel'
import type { LocalDiff, LocalEntry, LocalEvent, LocalFile, LocalMatch, LocalPage, LocalRun, LocalTask, LocalWorkspaceRecord } from './localWorkspaceModel'
import './local-workspace.css'

const errorText = (error: unknown) => {
  const message = error instanceof Error ? error.message : String(error)
  try { const detail = localObject(JSON.parse(message)); return typeof detail.message === 'string' ? detail.message + (detail.details && Object.keys(localObject(detail.details)).length ? `\n${localPrint(detail.details)}` : '') : message } catch { return message }
}
const key = () => crypto.randomUUID()
const query = (values: Record<string, string | number>) => new URLSearchParams(Object.entries(values).map(([name, value]) => [name, String(value)])).toString()
const initialWorkspace = () => new URLSearchParams(window.location.hash.slice(1)).get('workspace') || ''
const taskAgent = (task: LocalTask, events: LocalEvent[]) => task.agent_id || events.find(event => event.task_id === task.id && event.agent_id && event.agent_id !== 'main')?.agent_id || 'Agent 未记录'
function setLocation(workspaceId: string, runId = '') {
  const params = new URLSearchParams({ workspace: workspaceId })
  if (runId) params.set('local_run', runId)
  window.history.replaceState(null, '', `#${params}`)
}
function ErrorNotice({ message, retry }: { message: string; retry?: () => void }) {
  return message ? <div className="lw-error" role="alert"><p>{message}</p>{retry && <button className="text-button" onClick={retry}>重新读取</button>}</div> : null
}

export function LocalWorkspace({ canDevelop, modelReason }: { canDevelop: boolean; modelReason?: string }) {
  const [workspaceId, setWorkspaceId] = useState(initialWorkspace)
  useEffect(() => { const changed = () => setWorkspaceId(initialWorkspace()); window.addEventListener('hashchange', changed); return () => window.removeEventListener('hashchange', changed) }, [])
  function choose(id: string) { setWorkspaceId(id); setLocation(id) }
  return workspaceId ? <WorkspaceSession key={workspaceId} workspaceId={workspaceId} onBack={() => choose('')} canDevelop={canDevelop} modelReason={modelReason} /> : <WorkspaceList onSelect={choose} />
}

function WorkspaceList({ onSelect }: { onSelect: (id: string) => void }) {
  const [workspaces, setWorkspaces] = useState<LocalWorkspaceRecord[]>([])
  const [path, setPath] = useState(''), [name, setName] = useState('')
  const [loading, setLoading] = useState(true), [busy, setBusy] = useState(false), [error, setError] = useState(''), [refresh, setRefresh] = useState(0)
  const guard = useRef(false)
  useEffect(() => {
    const controller = new AbortController(); setLoading(true); setError('')
    void api<unknown>('/local-workspaces', { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setWorkspaces(localArray<LocalWorkspaceRecord>(value, 'workspaces')) })
      .catch(error => { if (!controller.signal.aborted) setError(errorText(error)) }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [refresh])
  async function register(event: FormEvent) {
    event.preventDefault(); if (guard.current || !path.trim()) return
    guard.current = true; setBusy(true); setError('')
    try { const workspace = await post<LocalWorkspaceRecord>('/local-workspaces', { path: path.trim(), ...(name.trim() ? { name: name.trim() } : {}) }); onSelect(workspace.id) }
    catch (error) { setError(errorText(error)) } finally { guard.current = false; setBusy(false) }
  }
  return <div className="local-workspace lw-list">
    <header className="lw-heading"><h1>本地工作区</h1><p>关联真实项目目录，查看代码并在独立候选中开发。</p></header>
    <form className="lw-register" onSubmit={register}>
      <h2>打开项目文件夹</h2><p className="lw-help">输入运行此服务的电脑上的绝对路径。已有 Git、普通目录和空目录均可关联。</p>
      <label>本机目录<input value={path} onChange={event => setPath(event.target.value)} placeholder="D:\项目\我的应用" required autoComplete="off" spellCheck={false} /></label>
      <label>项目名称<span className="lw-help">可选，留空使用文件夹名称</span><input value={name} onChange={event => setName(event.target.value)} maxLength={100} /></label>
      <ErrorNotice message={error} retry={() => setRefresh(value => value + 1)} />
      <button className="primary-button" type="submit" disabled={busy || !path.trim()}>{busy ? '正在关联…' : '打开目录'}</button>
    </form>
    <section className="lw-recent"><div className="lw-section-heading"><h2>最近关联</h2><button className="text-button" disabled={loading} onClick={() => setRefresh(value => value + 1)}>刷新</button></div>
      {loading ? <p className="lw-help" role="status">正在读取本地工作区…</p> : workspaces.length ? workspaces.map(workspace => <button key={workspace.id} className="lw-recent-item" onClick={() => onSelect(workspace.id)}><span><strong>{workspace.name}</strong><code>{workspace.path || workspace.root}</code><small>{workspace.available === false || workspace.exists === false || workspace.accessible === false ? '目录不可用，打开后查看原因' : `最近打开 ${localDate(workspace.last_opened_at || workspace.updated_at || workspace.created_at)}`}</small></span><span aria-hidden="true">→</span></button>) : !error && <p className="lw-help">还没有关联项目。在上方输入目录开始。</p>}
    </section>
  </div>
}

function WorkspaceSession({ workspaceId, onBack, canDevelop, modelReason }: { workspaceId: string; onBack: () => void; canDevelop: boolean; modelReason?: string }) {
  const [workspace, setWorkspace] = useState<LocalWorkspaceRecord | null>(null), [error, setError] = useState(''), [refresh, setRefresh] = useState(0)
  const [rules, setRules] = useState(''), [savingRules, setSavingRules] = useState(false)
  const [requirement, setRequirement] = useState(''), [allowCommands, setAllowCommands] = useState(false), [creating, setCreating] = useState(false)
  const [runs, setRuns] = useState<LocalRun[]>([]), [runId, setRunId] = useState(() => new URLSearchParams(window.location.hash.slice(1)).get('local_run') || '')
  const [git, setGit] = useState<unknown>(null), [gitError, setGitError] = useState('')
  const intent = useRef({ requirement: '', allowCommands: false, key: key() }), submitGuard = useRef(false)
  const base = `/local-workspaces/${encodeURIComponent(workspaceId)}`
  useEffect(() => {
    let current = true
    void api<LocalWorkspaceRecord>(base).then(value => {
      if (current && value.available !== false && (value.root || value.path)) return post<LocalWorkspaceRecord>('/local-workspaces', { path: value.root || value.path })
    }).catch(() => { /* Browsing below reports its own actionable error. */ })
    return () => { current = false }
  }, [base])
  useEffect(() => { const changed = () => setRunId(new URLSearchParams(window.location.hash.slice(1)).get('local_run') || ''); window.addEventListener('hashchange', changed); return () => window.removeEventListener('hashchange', changed) }, [])
  const loadRuns = useCallback(async () => { const value = await api<unknown>(`${base}/runs`); setRuns(localArray<LocalRun>(value, 'runs')) }, [base])
  useEffect(() => {
    let current = true; setError('')
    void api<LocalWorkspaceRecord>(base).then(value => { if (current) { setWorkspace(value); setRules((value.exclude_patterns || value.exclusions || []).join('\n')) } }).catch(error => { if (current) setError(errorText(error)) })
    void loadRuns().catch(error => { if (current) setError(errorText(error)) })
    void api<unknown>(`${base}/git`).then(value => { if (current) { setGit(value); setGitError('') } }).catch(error => { if (current) setGitError(errorText(error)) })
    return () => { current = false }
  }, [base, refresh, loadRuns])
  function openRun(id: string) { setRunId(id); setLocation(workspaceId, id) }
  async function saveRules(event: FormEvent) {
    event.preventDefault(); setSavingRules(true); setError('')
    try { const value = await api<LocalWorkspaceRecord>(`${base}/rules`, { method: 'PUT', body: JSON.stringify({ exclude_patterns: rules.split('\n').map(line => line.trim()).filter(Boolean) }) }); setWorkspace(value); setRefresh(value => value + 1) }
    catch (error) { setError(errorText(error)) } finally { setSavingRules(false) }
  }
  async function createRun(event: FormEvent) {
    event.preventDefault(); if (submitGuard.current || !requirement.trim() || !canDevelop) return
    submitGuard.current = true; setCreating(true); setError('')
    if (intent.current.requirement !== requirement.trim() || intent.current.allowCommands !== allowCommands) intent.current = { requirement: requirement.trim(), allowCommands, key: key() }
    try { const run = localRunValue(await post<unknown>(`${base}/runs`, { requirement: requirement.trim(), allow_commands: allowCommands, idempotency_key: intent.current.key })); openRun(run.id); setRequirement(''); intent.current = { requirement: '', allowCommands: false, key: key() }; await loadRuns() }
    catch (error) { setError(errorText(error)) } finally { submitGuard.current = false; setCreating(false) }
  }
  return <div className="local-workspace">
    <button className="text-button lw-back" onClick={onBack}>← 所有本地工作区</button>
    <header className="lw-heading"><div><h1>{workspace?.name || '读取工作区…'}</h1>{workspace && <code className="lw-directory">{workspace.path || workspace.root}</code>}</div><button className="secondary-button" onClick={() => setRefresh(value => value + 1)}>刷新目录</button></header>
    <ErrorNotice message={error} retry={() => setRefresh(value => value + 1)} />
    {workspace && <>
      <details className="lw-settings"><summary>目录排除规则与 Git 状态</summary><p className="lw-help">扫描和候选会按这些规则跳过依赖、缓存及生成内容。修改规则后，新建候选采用新规则。</p><form onSubmit={saveRules}><label>排除规则，每行一项<textarea value={rules} onChange={event => setRules(event.target.value)} rows={6} spellCheck={false} /></label><button className="secondary-button" disabled={savingRules}>{savingRules ? '正在保存…' : '保存规则'}</button></form>{gitError ? <ErrorNotice message={gitError} /> : <details><summary>查看实际 Git 状态</summary><pre className="lw-output">{localPrint(git)}</pre></details>}</details>
      <div className="lw-columns"><FileBrowser key={`${workspaceId}:${refresh}`} base={base} /><section className="lw-development" aria-label="项目开发">
        <form className="lw-compose" onSubmit={createRun}><h2>提出需求</h2><p className="lw-help">描述症状、功能或想创建的应用。主 Agent 按需读取项目，并动态分配子 Agent。</p><label className="sr-only" htmlFor="local-requirement">本地项目需求</label><textarea id="local-requirement" value={requirement} onChange={event => setRequirement(event.target.value)} rows={4} maxLength={8000} placeholder="例如：列表在切换筛选后显示了重复条目，请定位并修复，保留现有功能。" onKeyDown={event => { if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form?.requestSubmit() } }} />
          <label className="lw-checkbox"><input type="checkbox" checked={allowCommands} onChange={event => setAllowCommands(event.target.checked)} />允许在候选目录运行本机测试和构建命令</label><p className="lw-help">命令使用此电脑的 Python、Node 和当前用户权限。未勾选时，命令请求会等待许可。原项目仅在审查并确认应用后写入。</p><div className="lw-compose-footer"><span className="lw-help">多 Agent 智能协同 · Ctrl / Cmd + Enter</span><button className="primary-button" disabled={creating || !requirement.trim() || !canDevelop}>{creating ? '正在建立候选…' : '开始开发'}</button></div>{!canDevelop && <p className="lw-warning">{modelReason || '请先连接后端并配置 DeepSeek 官方模型。'}</p>}
        </form>
        {runs.length > 0 && <label className="lw-run-picker">开发工单<select value={runId} onChange={event => openRun(event.target.value)}><option value="">选择工单查看过程与候选</option>{runs.map(run => <option key={run.id} value={run.id}>{localStatus[run.status] || run.status} · {run.requirement.slice(0, 60)}</option>)}</select></label>}
        {runId && <RunSession key={runId} workspaceId={workspaceId} runId={runId} allowCommands={allowCommands} onUpdated={() => { void loadRuns().catch(() => {}) }} />}
      </section></div>
    </>}
  </div>
}

function FileBrowser({ base }: { base: string }) {
  const [path, setPath] = useState(''), [offset, setOffset] = useState(0), [page, setPage] = useState<LocalPage | null>(null)
  const [searchMode, setSearchMode] = useState('content'), [searchDraft, setSearchDraft] = useState(''), [search, setSearch] = useState(''), [loading, setLoading] = useState(false), [error, setError] = useState('')
  const [filePath, setFilePath] = useState(''), [line, setLine] = useState(1), [file, setFile] = useState<LocalFile | null>(null), [fileError, setFileError] = useState(''), [reading, setReading] = useState(false)
  const [column, setColumn] = useState(0), previousSegments = useRef<{ line: number; column: number }[]>([])
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    const controller = new AbortController(); setLoading(true); setError(''); setPage(null)
    const url = search ? `${base}/search?${query({ q: search, path, mode: searchMode, offset, limit: 80 })}` : `${base}/tree?${query({ path, offset, limit: 80 })}`
    void api<LocalPage>(url, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setPage(value) }).catch(error => { if (!controller.signal.aborted) setError(errorText(error)) }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [base, path, search, searchMode, offset, refresh])
  useEffect(() => {
    if (!filePath) return
    const controller = new AbortController(); setReading(true); setFile(null); setFileError('')
    void api<LocalFile>(`${base}/file?${query({ path: filePath, start_line: line, start_column: column, limit: 160 })}`, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setFile(value) }).catch(error => { if (!controller.signal.aborted) setFileError(errorText(error)) }).finally(() => { if (!controller.signal.aborted) setReading(false) })
    return () => controller.abort()
  }, [base, filePath, line, column, refresh])
  function openFile(next: string, start = 1) { previousSegments.current = []; setFilePath(next); setLine(start); setColumn(0) }
  const entries = page?.entries || [], matches = page?.matches || []
  const more = page?.has_more || page?.truncated || (page?.total != null && offset + (search ? matches.length : entries.length) < page.total) || page?.next_offset != null || page?.next_cursor != null
  return <section className="lw-browser" aria-label="目录浏览与检索"><div className="lw-section-heading"><h2>项目文件</h2><button className="text-button" onClick={() => setRefresh(value => value + 1)}>刷新</button></div>
    <form className="lw-search" onSubmit={event => { event.preventDefault(); setSearch(searchDraft.trim()); setOffset(0) }}><label className="sr-only" htmlFor="local-search">检索关键词</label><input id="local-search" maxLength={200} value={searchDraft} onChange={event => setSearchDraft(event.target.value)} placeholder={searchMode === 'content' ? '代码关键词' : '文件名关键词'} /><label className="sr-only" htmlFor="local-search-mode">检索范围</label><select id="local-search-mode" value={searchMode} onChange={event => { setSearchMode(event.target.value); setOffset(0) }}><option value="content">内容</option><option value="filename">文件名</option></select><button className="secondary-button" disabled={loading}>搜索</button></form>
    <div className="lw-breadcrumb"><button className="text-button" onClick={() => { setPath(''); setOffset(0); setSearch(''); setSearchDraft('') }}>根目录</button><code>{path ? `/ ${path}` : '/'}</code>{path && <button className="text-button" onClick={() => { setPath(path.split('/').slice(0, -1).join('/')); setOffset(0) }}>上一级</button>}{search && <button className="text-button" onClick={() => { setSearch(''); setSearchDraft(''); setOffset(0) }}>清除搜索</button>}</div>
    <ErrorNotice message={error} retry={() => setRefresh(value => value + 1)} />
    {loading ? <p className="lw-help" role="status">正在读取{search ? '搜索结果' : '目录'}…</p> : <><div className="lw-file-list">{search ? matches.map((match, index) => <button key={`${match.path}:${match.line ?? match.line_number}:${index}`} onClick={() => openFile(match.path, match.line || match.line_number || 1)}><span><code>{match.path}</code>{(match.line || match.line_number) && <small>第 {match.line || match.line_number} 行</small>}</span>{(match.text || match.content) && <small className="lw-match">{match.text || match.content}</small>}</button>) : entries.map((entry: LocalEntry) => { const directory = entry.type === 'directory' || entry.type === 'dir' || entry.kind === 'directory' || entry.is_dir; return <button key={entry.path} disabled={entry.excluded || entry.type === 'link'} onClick={() => { if (directory) { setPath(entry.path); setOffset(0) } else openFile(entry.path) }}><span><span className="lw-file-symbol" aria-hidden="true">{directory ? '▸' : '·'}</span><code>{entry.name || entry.path}</code></span><small>{entry.type === 'link' ? '链接，不跟随' : entry.excluded ? entry.reason || '已排除' : directory ? '目录' : entry.size != null ? `${entry.size.toLocaleString()} B` : '文件'}</small></button> })}{!error && !(search ? matches.length : entries.length) && <p className="lw-help">{search ? '此范围内没有匹配结果。' : '此目录没有可浏览的文件。'}</p>}</div><div className="lw-pagination"><button className="text-button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 80))}>上一页</button><span>{page?.total != null ? `${offset + 1}–${offset + (search ? matches.length : entries.length)} / ${page.total}` : `第 ${Math.floor(offset / 80) + 1} 页`}</span><button className="text-button" disabled={!more} onClick={() => setOffset(page?.next_offset ?? page?.next_cursor ?? offset + 80)}>下一页</button></div></>}
    {page && ((page.skipped?.length || 0) > 0 || (page.internal_exclusions?.length || 0) > 0) && <details className="lw-scan-notes"><summary>本次浏览跳过的路径与保护规则</summary>{page.internal_exclusions?.length ? <p className="lw-help">固定保护规则：{page.internal_exclusions.join('、')}。这些内容不会发送给模型。</p> : null}{(page.skipped?.length || 0) > 0 && <pre className="lw-output">{localPrint(page.skipped)}</pre>}</details>}
    {filePath && <div className="lw-file-view"><div className="lw-section-heading"><h3><code>{filePath}</code></h3><button className="text-button" onClick={() => setFilePath('')}>关闭文件</button></div><ErrorNotice message={fileError} retry={() => setRefresh(value => value + 1)} />{reading ? <p className="lw-help" role="status">正在分段读取…</p> : file && <>{file.binary ? <p className="lw-help">二进制文件，仅保留元数据，不显示为文本。</p> : <><p className="lw-help">第 {file.start_line ?? line}–{file.end_line ?? line + Math.max(0, localFileContent(file).split('\n').length - 1)} 行{file.total_lines != null ? `，共 ${file.total_lines} 行` : ''}{column > 0 ? ` · 从第 ${column + 1} 列继续` : ''}{file.encoding ? ` · ${file.encoding}` : ''}{file.truncated ? ' · 输出已截断' : ''}</p><pre className="lw-code" tabIndex={0} aria-label={`${filePath} 文件内容`}><code>{localFileContent(file)}</code></pre><div className="lw-pagination"><button className="text-button" disabled={!previousSegments.current.length} onClick={() => { const previous = previousSegments.current.pop(); if (previous) { setLine(previous.line); setColumn(previous.column) } }}>上一段</button><button className="text-button" disabled={!(file.next_start_line != null || file.has_more || file.truncated || (file.total_lines != null && (file.end_line ?? line + 159) < file.total_lines))} onClick={() => { previousSegments.current.push({ line, column }); setLine(file.next_start_line ?? (file.end_line ?? line + 159) + 1); setColumn(file.next_start_column ?? 0) }}>后续片段</button></div></>}{file.sha256 && <p className="lw-hash">SHA-256 {file.sha256}</p>}</>}</div>}
  </section>
}

function RunSession({ workspaceId, runId, allowCommands, onUpdated }: { workspaceId: string; runId: string; allowCommands: boolean; onUpdated: () => void }) {
  const [run, setRun] = useState<LocalRun | null>(null), [error, setError] = useState(''), [notice, setNotice] = useState(''), [refresh, setRefresh] = useState(0), [busy, setBusy] = useState('')
  const [budgetDraft, setBudgetDraft] = useState('')
  const [budgetBadInput, setBudgetBadInput] = useState(false), budgetInput = useRef<HTMLInputElement>(null)
  const [message, setMessage] = useState(''), [command, setCommand] = useState(''), [commandConfirmed, setCommandConfirmed] = useState(false), [confirmApply, setConfirmApply] = useState(false), [showGraph, setShowGraph] = useState(false), [selectedTask, setSelectedTask] = useState('')
  const dialog = useRef<HTMLDialogElement>(null), opener = useRef<HTMLElement | null>(null), guard = useRef(false), applyKey = useRef(key())
  const reviewedCandidate = useRef<{ fingerprint: string; diff: string } | null>(null), messageIntent = useRef({ message: '', key: key() })
  const base = `/local-runs/${encodeURIComponent(runId)}`
  useEffect(() => {
    let current = true, timer: ReturnType<typeof setTimeout>
    async function poll() {
      try { const value = localRunValue(await api<unknown>(base)); if (!current) return; if (value.workspace_id !== workspaceId) throw new ApiError(404, '此工单不属于当前工作区。请从当前项目的工单列表重新选择。'); setRun(value); setError(''); if (localActive(value.status)) timer = setTimeout(poll, 1200) }
      catch (error) { if (!current) return; setError(errorText(error)); if (!(error instanceof ApiError && error.status === 404)) timer = setTimeout(poll, 5000) }
    }
    void poll(); return () => { current = false; clearTimeout(timer) }
  }, [base, workspaceId, refresh])
  useEffect(() => {
    if (confirmApply && !dialog.current?.open) { opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; dialog.current?.showModal() }
    if (!confirmApply && dialog.current?.open) dialog.current.close()
  }, [confirmApply])
  function closeApply() { setConfirmApply(false); requestAnimationFrame(() => opener.current?.focus()) }
  async function action(name: string, payload: unknown = {}) {
    if (guard.current) return
    guard.current = true; setBusy(name); setError(''); setNotice('')
    try { if (name === 'resume' && (budgetBadInput || budgetInput.current?.validity.badInput || (budgetDraft && (!Number.isInteger(Number(budgetDraft)) || Number(budgetDraft) < 16000 || Number(budgetDraft) > 1000000)))) throw new Error('工单预算须为16000至1000000的整数。'); const value = await api<unknown>(`${base}/${name}`, { method: 'POST', body: JSON.stringify(payload), signal: AbortSignal.timeout(name === 'commands' ? 75000 : 30000) }); setNotice(name === 'apply' ? '应用请求已返回，请核对下方实际应用记录。' : name === 'messages' ? '补充信息已记录。' : name === 'stop' ? '停止请求已记录，等待在途动作结算。' : name === 'commands' ? '命令已返回，查看实际输出与退出码。' : '继续请求已返回。'); if (name === 'messages') { setMessage(''); messageIntent.current = { message: '', key: key() } } if (name === 'apply') closeApply(); const next = localRunValue(value); if (next.id === runId) setRun(next); setRefresh(value => value + 1); onUpdated() }
    catch (error) { setError(errorText(error)) } finally { guard.current = false; setBusy('') }
  }
  const events = run?.events || [], tasks = run?.tasks || [], commands = run?.commands || [], diff: LocalDiff = run?.diff || {}
  const active = !!run && localActive(run.status), pendingCommand = localObject(run?.pending_command)
  const modelCalls = localArray<Record<string, unknown>>(run?.model_calls), knownTokens = modelCalls.reduce((sum, call) => sum + Number(localObject(call.usage).total_tokens || 0), 0)
  const diffText = diff.unified_diff || (diff.changes || diff.files || []).map(file => file.diff || `${file.kind || file.status || '修改'} ${file.path}${file.binary ? '（二进制文件）' : ''}`).join('\n\n')
  const candidateReviewed = !!diff.fingerprint && run?.verified_fingerprint === diff.fingerprint && localObject(run?.review).passed === true && run?.unknown_settlement !== true
  return <section className="lw-run" aria-label="本地工单详情">
    <ErrorNotice message={error} retry={() => setRefresh(value => value + 1)} />{notice && <p className="lw-notice" role="status">{notice}</p>}
    {!run ? !error && <p className="lw-help" role="status">正在读取工单…</p> : <>
      <header className="lw-run-heading"><div><h2>{localStatus[run.status] || run.status}</h2><p>{run.summary || run.error || '查看下方已记录的动作与结果。'}</p></div><button className="text-button" disabled={!!busy} onClick={() => setRefresh(value => value + 1)}>刷新记录</button></header><p className="lw-run-id">工单 {run.id} · {localDate(run.updated_at || run.created_at)}</p><details className="lw-request"><summary>本次需求</summary><p>{run.requirement}</p>{run.candidate_path && <p className="lw-directory">候选目录：{run.candidate_path}</p>}</details>
      {!active && !run.applied && <label className="lw-budget">继续时的工单模型预算（tokens）<input ref={budgetInput} type="number" min={16000} max={1000000} step={1} value={budgetDraft} onInput={event => setBudgetBadInput(event.currentTarget.validity.badInput)} placeholder={String(run.budget_tokens_limit || 240000)} onChange={event => setBudgetDraft(event.target.value)} /><span className="lw-help">已记录 {knownTokens.toLocaleString()} tokens、{modelCalls.length} 条请求记录。当前上限 {String(run.budget_tokens_limit || 240000)}。留空保留当前值，调整会记录在工单中，历史用量不会清零；未知结算仍不能继续。</span></label>}
      <div className="lw-run-actions">{active && <button className="secondary-button" disabled={!!busy} onClick={() => void action('stop')}>{busy === 'stop' ? '正在请求停止…' : '停止任务'}</button>}{['stopped', 'interrupted', 'blocked', 'failed', 'waiting_permission', 'needs_review'].includes(run.status) && <button className="secondary-button" disabled={!!busy || run.unknown_settlement === true} onClick={() => void action('resume', { allow_commands: allowCommands || run.allow_commands === true, ...(budgetDraft ? { max_tokens: Number(budgetDraft) } : {}) })}>{busy === 'resume' ? '正在继续…' : allowCommands ? '继续并允许候选命令' : '继续任务'}</button>}<button className="text-button" onClick={() => { const blob = new Blob([JSON.stringify(run, null, 2)], { type: 'application/json' }), url = URL.createObjectURL(blob), link = document.createElement('a'); link.href = url; link.download = `local-run-${run.id}.json`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000) }}>导出当前记录</button></div>
      {run.unknown_settlement === true && <div className="lw-warning">在途模型结果或用量尚未确认，候选已保留。为避免重复请求，当前工单暂停恢复。</div>}{run.status === 'waiting_permission' && <div className="lw-warning"><p>Agent 请求运行候选命令，正在等待许可。</p>{Object.keys(pendingCommand).length > 0 && <pre className="lw-output">{localPrint(pendingCommand)}</pre>}<p>可勾选上方的候选命令许可后继续，或在下方输入并确认单条命令。</p></div>}
      <form className="lw-message" onSubmit={event => { event.preventDefault(); if (message.trim()) { if (messageIntent.current.message !== message.trim()) messageIntent.current = { message: message.trim(), key: key() }; void action('messages', { message: message.trim(), message_id: messageIntent.current.key }) } }}><label>补充或调整需求<textarea value={message} onChange={event => setMessage(event.target.value)} rows={2} maxLength={8000} placeholder="补充信息会记录在当前工单中。" /></label><button className="secondary-button" disabled={!!busy || !message.trim() || run.status === 'applied'}>{busy === 'messages' ? '正在记录…' : '发送补充'}</button></form>
      <section className="lw-collaboration"><div className="lw-section-heading"><h3>协作与回执</h3><button className="text-button" onClick={() => setShowGraph(value => !value)} disabled={!tasks.length} aria-expanded={showGraph}>{showGraph ? '收起协作图' : '查看协作图'}</button></div>{showGraph && <TaskGraph tasks={tasks} events={events} selected={selectedTask} onSelect={setSelectedTask} />}{tasks.length ? <div className="lw-task-grid">{tasks.map((task: LocalTask) => <article key={task.id} className={`lw-task lw-task-${task.status || 'unknown'}`}><div><strong>{task.title || task.name || task.id}</strong><span>{localStatus[task.status || ''] || task.status || '状态未记录'}</span></div><small>{taskAgent(task, events)} · {task.id}</small>{task.depends_on?.length ? <p>依赖：{task.depends_on.join('、')}</p> : null}{task.waiting_reason && <p className="lw-warning">{task.waiting_reason}</p>}{(task.summary || task.instruction) && <p>{task.summary || task.instruction}</p>}<details><summary>任务范围和实际回执</summary><pre className="lw-output">{localPrint(task)}</pre></details></article>)}</div> : <p className="lw-help">尚无已记录的子任务。主 Agent 的动作显示在事件记录中。</p>}</section>
      <details className="lw-evidence" open={commands.length > 0}><summary>实际命令与测试结果{commands.length ? `（${commands.length}）` : ''}</summary>{commands.length ? commands.map((receipt, index) => <CommandReceipt key={String(receipt.id || index)} receipt={receipt} />) : <p className="lw-help">尚无真实命令回执，不能据此确认测试通过。</p>}<form className="lw-command-form" onSubmit={event => { event.preventDefault(); try { const argv = parseLocalCommand(command); if (commandConfirmed) void action('commands', { argv, timeout: 60, confirmed: true }) } catch (error) { setError(errorText(error)) } }}><label>在候选中执行命令<input value={command} onChange={event => { setCommand(event.target.value); setCommandConfirmed(false) }} placeholder={'["python", "-m", "unittest", "discover"]'} spellCheck={false} /></label><label className="lw-checkbox"><input type="checkbox" checked={commandConfirmed} onChange={event => setCommandConfirmed(event.target.checked)} />确认使用本机权限执行这条候选命令</label><button className="secondary-button" disabled={!!busy || active || !command.trim() || !commandConfirmed || run.status === 'applied'}>{busy === 'commands' ? '正在执行…' : '运行命令'}</button></form></details>
      <section className="lw-review"><h3>候选差异与应用</h3>{run.review != null && <details className="lw-evidence"><summary>独立模型审查意见</summary><pre className="lw-output">{localPrint(run.review)}</pre></details>}{diffText ? <pre className="lw-code lw-diff" tabIndex={0} aria-label="候选文件差异"><code>{diffText.split('\n').map((line, index) => <span key={index} className={line.startsWith('+') ? 'lw-added' : line.startsWith('-') ? 'lw-deleted' : ''}>{line || ' '}</span>)}</code></pre> : <p className="lw-help">尚无可展示的候选差异。</p>}{run.status === 'applied' || run.applied ? <p className="lw-notice">此候选已应用。实际写回结果可在应用记录中回查。</p> : <><p className="lw-help">应用时逐文件核对原目录与任务基线。检测到用户修改时保留候选并报告冲突。</p>{run.status === 'needs_review' && !candidateReviewed && <p className="lw-warning">当前候选缺少匹配的测试或独立审查凭证。补充需求后请继续工单完成复核。</p>}<button className="primary-button" disabled={!!busy || active || run.status !== 'needs_review' || !diffText || !candidateReviewed} onClick={() => { if (reviewedCandidate.current?.fingerprint !== diff.fingerprint) applyKey.current = key(); reviewedCandidate.current = { fingerprint: diff.fingerprint || '', diff: diffText }; setConfirmApply(true) }}>审查并应用到原目录</button></>}<details><summary>完整差异与应用记录</summary><pre className="lw-output">{localPrint({ diff: run.diff, application: run.application, apply: run.apply_result, apply_state: run.apply_state, applied: run.applied })}</pre></details></section>
      <details className="lw-evidence"><summary>完整事件记录（{events.length}）</summary><div className="lw-events">{events.map((event: LocalEvent, index) => <article key={event.id ?? index}><div><strong>{localEventNames[event.type] || event.type}</strong><time>{localDate(event.timestamp || event.created_at)}</time></div>{(event.agent_id || event.task_id) && <small>{[event.agent_id, event.task_id].filter(Boolean).join(' · ')}</small>}<p>{event.message || '事件未记录说明文字'}</p>{event.data != null && <details><summary>查看来源与结果</summary><pre className="lw-output">{localPrint(event.data)}</pre></details>}</article>)}</div></details>
      {(run.usage || run.model_usage || run.model_calls) != null && <details className="lw-evidence"><summary>模型资源记录</summary><pre className="lw-output">{localPrint(run.usage || run.model_usage || run.model_calls)}</pre></details>}
    </>}
    <dialog className="lw-apply-dialog" ref={dialog} aria-labelledby="local-apply-title" onCancel={closeApply} onClose={() => { if (confirmApply) closeApply() }}><h2 id="local-apply-title">应用候选到原目录</h2><p>请确认已经审查文件差异和实际测试结果。系统将核对任务基线后写回原目录，冲突时保留候选。</p><p className="lw-help">工单 {runId}</p><p className="lw-hash">审查候选 {reviewedCandidate.current?.fingerprint}</p><details><summary>本次确认的差异</summary><pre className="lw-output">{reviewedCandidate.current?.diff}</pre></details><ErrorNotice message={error} /><div className="lw-run-actions"><button className="secondary-button" disabled={busy === 'apply'} onClick={closeApply}>返回审查</button><button className="primary-button" disabled={!!busy} onClick={() => void action('apply', { confirmed: true, idempotency_key: applyKey.current, expected_fingerprint: reviewedCandidate.current?.fingerprint })}>{busy === 'apply' ? '正在应用…' : '确认应用'}</button></div></dialog>
  </section>
}

function CommandReceipt({ receipt }: { receipt: Record<string, unknown> }) {
  return <article className="lw-command-receipt"><strong>{localCommandOutcome(receipt)}</strong><code>{Array.isArray(receipt.argv) ? receipt.argv.map(localPrint).join(' ') : localPrint(receipt.command)}</code>{receipt.cwd != null && <small>执行目录：{String(receipt.cwd)}</small>}<pre className="lw-output">{[receipt.output, receipt.stdout, receipt.stderr, receipt.error].filter(Boolean).map(localPrint).join('\n') || '没有已记录的文本输出。'}</pre><details><summary>完整命令回执</summary><pre className="lw-output">{localPrint(receipt)}</pre></details></article>
}

function TaskGraph({ tasks, events, selected, onSelect }: { tasks: LocalTask[]; events: LocalEvent[]; selected: string; onSelect: (id: string) => void }) {
  const graphRoot = useRef<HTMLDivElement>(null)
  function closeTaskDetail() {
    const node = Array.from(graphRoot.current?.querySelectorAll<SVGElement>('[data-task-id]') || []).find(node => node.dataset.taskId === selected)
    onSelect('')
    requestAnimationFrame(() => node?.focus())
  }
  const depth = new Map<string, number>(), taskMap = new Map(tasks.map(task => [task.id, task]))
  function level(id: string, visiting = new Set<string>()): number {
    if (depth.has(id)) return depth.get(id)!
    if (visiting.has(id)) return 0
    visiting.add(id)
    const value = Math.min(tasks.length, Math.max(0, ...(taskMap.get(id)?.depends_on || []).filter(id => taskMap.has(id)).map(parent => level(parent, new Set(visiting)) + 1)))
    depth.set(id, value); return value
  }
  const rows = new Map<number, number>(), positions = new Map<string, { x: number; y: number }>()
  tasks.forEach(task => { const column = level(task.id), row = rows.get(column) || 0; rows.set(column, row + 1); positions.set(task.id, { x: 20 + column * 235, y: 24 + row * 116 }) })
  const width = Math.max(260, (Math.max(0, ...depth.values()) + 1) * 235 + 20), height = Math.max(150, Math.max(0, ...rows.values()) * 116 + 35)
  const focused = tasks.find(task => task.id === selected), focusedEvents = events.filter(event => event.task_id === selected)
  return <div className="lw-graph" ref={graphRoot}><p className="lw-help">连线表示任务依赖；位置不代表实际并发。选择节点查看派发、工具和回执。</p><div className="lw-graph-scroll" tabIndex={0} aria-label="实际多 Agent 协作图，可横向滚动"><svg width={width} height={height} role="group" aria-label="子任务依赖关系"><defs><marker id="local-task-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" /></marker></defs>{tasks.flatMap(task => (task.depends_on || []).filter(id => positions.has(id)).map(parent => { const from = positions.get(parent)!, to = positions.get(task.id)!; return <path key={`${parent}:${task.id}`} className="lw-graph-edge" d={`M ${from.x + 200} ${from.y + 42} C ${from.x + 220} ${from.y + 42}, ${to.x - 20} ${to.y + 42}, ${to.x} ${to.y + 42}`} markerEnd="url(#local-task-arrow)" /> }))}{tasks.map(task => { const position = positions.get(task.id)!; const actual = events.filter(event => event.task_id === task.id && ['dispatch', 'task_result', 'tool_result'].includes(event.type)); return <g key={task.id} data-task-id={task.id} className={`lw-graph-node lw-graph-${task.status || 'unknown'} ${selected === task.id ? 'is-selected' : ''}`} transform={`translate(${position.x} ${position.y})`} role="button" tabIndex={0} aria-label={`${task.title || task.name || task.id}，${localStatus[task.status || ''] || task.status || '状态未记录'}`} aria-pressed={selected === task.id} onClick={() => onSelect(selected === task.id ? '' : task.id)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect(selected === task.id ? '' : task.id) } }}><title>{task.title || task.name || task.id}</title><rect width="200" height="87" rx="6" /><text x="12" y="22" className="lw-graph-title">{(task.name || task.id).slice(0, 22)}</text><text x="12" y="43">{localStatus[task.status || ''] || task.status || '状态未记录'}</text><text x="12" y="65">{taskAgent(task, events)} · {actual.length} 条动作</text></g> })}</svg></div>{focused && <section className="lw-graph-detail" aria-label="选中任务的实际活动"><div className="lw-section-heading"><h3>{focused.name || focused.id}</h3><button className="text-button" onClick={closeTaskDetail}>关闭任务详情</button></div><p className="lw-help">{taskAgent(focused, events)} · {focused.id}</p><details className="lw-graph-instruction"><summary>完整任务指令</summary><p>{focused.instruction || focused.title || focused.name || focused.id}</p></details>{focusedEvents.length ? focusedEvents.map((event, index) => <article key={event.id ?? index}><strong>{localEventNames[event.type] || event.type}</strong><p>{event.message || '事件未记录说明文字'}</p>{event.data != null && <details><summary>工具、文件与回执</summary><pre className="lw-output">{localPrint(event.data)}</pre></details>}</article>) : <p className="lw-help">此任务尚未记录派发或工具动作。</p>}<details><summary>完整任务范围与结果</summary><pre className="lw-output">{localPrint(focused)}</pre></details></section>}</div>
}
