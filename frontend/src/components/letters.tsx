import React, { useEffect, useMemo, useState } from 'react'
import { api, ApiError, getToken } from '../api'
import { useApp } from '../store'
import {
  type CostEstimate, type JobQueryResult, type Letter, type LetterImport, type LetterJob,
  type LetterManifest, fileUrlWithToken,
} from '../types'
import { Badge, Modal } from './ui'

export function LetterPreviewThumb({ letter, big }: { letter: Letter; big?: boolean }) {
  const token = getToken() ?? ''
  if (!letter.preview_file) return <span className="muted small">无预览</span>
  const url = fileUrlWithToken(letter.preview_file.preview_url, token)
  return (
    <a href={url} target="_blank" rel="noreferrer" title={`${letter.letter_no} 预览`}>
      <img src={url} alt={`${letter.letter_no} 预览`}
        style={{ width: big ? 200 : 52, height: big ? 283 : 74, objectFit: 'cover', borderRadius: 6, border: '1px solid var(--line)' }} />
    </a>
  )
}

export function LetterCostBar({ estimate }: { estimate: CostEstimate }) {
  if (!estimate || estimate.letters === 0) return null
  return (
    <div className="cost-bar">
      <div className="cost-item">
        <div className="cost-label">一封一作业</div>
        <div className="cost-value">{estimate.per_letter.jobs} 作业 · {estimate.per_letter.total_seconds}s</div>
        <div className="cost-sub">开机准备 {estimate.per_letter.prep_seconds}s</div>
      </div>
      <div className="cost-item good">
        <div className="cost-label">合派（每批最多 {estimate.batch.max_batch} 封）</div>
        <div className="cost-value">{estimate.batch.jobs} 批 · {estimate.batch.total_seconds}s</div>
        <div className="cost-sub">开机准备 {estimate.batch.prep_seconds}s</div>
      </div>
      <div className="cost-note">
        {estimate.letters} 封不故障时：单封共 {estimate.per_letter.total_seconds}s、合派 {estimate.batch.jobs} 批共 {estimate.batch.total_seconds}s。
        一封一作业准备多但每封可独立撤回；合派少做开机准备，却把更多尚未印出的个人信件提前锁进不可单独取消的作业。
      </div>
    </div>
  )
}

export function LetterImportResult({ imp }: { imp: LetterImport | null }) {
  if (!imp) return null
  return (
    <div>
      <div className="flex gap-8 items-center wrap mb-8">
        <b>{imp.original_name || '（未命名）'}</b>
        <span className="badge badge-gray">UTF-8</span>
        {imp.status === 'validated'
          ? <span className="badge badge-green">校验通过 · {imp.row_count} 封</span>
          : <span className="badge badge-red">校验未通过 · 未生成信件</span>}
        {imp.csv_sha256 && <span className="small muted">摘要 {imp.csv_sha256.slice(0, 12)}…</span>}
      </div>
      {imp.warnings?.length > 0 && (
        <div className="small muted" style={{ marginBottom: 6 }}>{imp.warnings.map((w) => `行 ${w.row}：${w.message}`).join('；')}</div>
      )}
      {imp.errors?.length > 0 && (
        <div className="table-wrap">
          <table className="data">
            <thead><tr><th>行号</th><th>字段</th><th>错误码</th><th>说明</th></tr></thead>
            <tbody>
              {imp.errors.map((e, i) => (
                <tr key={i}>
                  <td className="num">{e.row}</td>
                  <td>{e.field ?? '—'}</td>
                  <td className="mono small">{e.code}</td>
                  <td className="small">{e.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

export function LetterManifestModal({ open, manifest, mode, setMode, onClose, onRelease }: {
  open: boolean
  manifest: LetterManifest | null
  mode: 'per_letter' | 'batch'
  setMode: (m: 'per_letter' | 'batch') => void
  onClose: () => void
  onRelease: (m: LetterManifest) => void
}) {
  const token = getToken() ?? ''
  const [confirmed, setConfirmed] = useState<Set<string>>(new Set())
  useEffect(() => { setConfirmed(new Set()) }, [manifest?.manifest_sha256, open])
  if (!open || !manifest) return null
  const allConfirmed = confirmed.size === manifest.entries.length && manifest.entries.every((e) => confirmed.has(e.letter_no))
  return (
    <Modal open={open} onClose={onClose} wide title={`核对逐封收件清单 · ${manifest.letter_order_no}`}
      footer={<>
        <button className="btn" onClick={onClose}>再看看</button>
        <button className="btn btn-primary" disabled={!allConfirmed || !manifest.previews_ok} onClick={() => onRelease(manifest)}>
          {allConfirmed ? `确认放行 ${manifest.letter_count} 封` : `逐封确认（${confirmed.size}/${manifest.letter_count}）`}
        </button>
      </>}>
      <div className="small muted mb-8">
        以下为客户可读的逐封清单：每位实际字段与逐封预览（点击查看完整预览）。摘要只用于绑定文件，不代替您阅读内容。
        清单摘要 {manifest.manifest_sha256.slice(0, 16)}… · CSV {manifest.import.original_name} · 模板签名 {manifest.template_hash.slice(0, 12)}…
      </div>
      <div className="field flex gap-8 items-center wrap">
        <label className="small"><b>派发模式：</b></label>
        <button className={`btn btn-sm ${mode === 'per_letter' ? 'btn-primary' : ''}`} onClick={() => setMode('per_letter')}>一封一作业（未派可撤）</button>
        <button className={`btn btn-sm ${mode === 'batch' ? 'btn-primary' : ''}`} onClick={() => setMode('batch')}>合派（每批≤20，已接受只能停批待核）</button>
        <span className="small muted">放行即按所选模式记录；两种模式都提供每封取消申请与最终结果。</span>
      </div>
      {!manifest.previews_ok && <div className="badge badge-red mb-8">逐封预览字节不完整，禁止放行</div>}
      <div style={{ maxHeight: 460, overflowY: 'auto', border: '1px solid var(--line)', borderRadius: 8 }}>
        <table className="data">
          <thead><tr><th>确认</th><th>信件号/行</th><th>预览</th><th>实际字段</th><th>预览摘要</th></tr></thead>
          <tbody>
            {manifest.entries.map((e) => {
              const address = e.fields.find((f) => f.field === '邮寄地址' || f.field === '地址')?.value ?? ''
              return (
                <tr key={e.letter_no}>
                  <td><input type="checkbox" checked={confirmed.has(e.letter_no)}
                    onChange={(ev) => {
                      const next = new Set(confirmed)
                      if (ev.target.checked) next.add(e.letter_no); else next.delete(e.letter_no)
                      setConfirmed(next)
                    }} /></td>
                  <td className="mono small"><b>{e.letter_no}</b><div className="muted">行 {e.row_no}</div></td>
                  <td>
                    {e.preview_url
                      ? <a href={fileUrlWithToken(e.preview_url, token)} target="_blank" rel="noreferrer">
                          <img src={fileUrlWithToken(e.preview_url, token)} alt="" style={{ width: 48, height: 68, objectFit: 'cover', border: '1px solid var(--line)', borderRadius: 4 }} />
                        </a>
                      : <span className="muted small">—</span>}
                    {!e.preview_ok && <div className="badge badge-red">字节异常</div>}
                  </td>
                  <td className="small">
                    {e.fields.map((f) => (
                      <div key={f.field}><span className="muted">{f.label}：</span>{f.value || <span style={{ color: 'var(--red)' }}>（缺）</span>}</div>
                    ))}
                    (地址预览：<span className="muted">{address.slice(0, 2)}****{address.slice(-2)}</span>)
                  </td>
                  <td className="mono small">{e.preview_sha256.slice(0, 12)}…</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="small muted mt-8">勾选全部信件号后才能放行；资料或映射任一变化都会使旧授权失效，必须重新确认受影响清单。</div>
    </Modal>
  )
}

// -------------------------------------------------------------------------
// 作业与设备面板
// -------------------------------------------------------------------------
export function LetterJobs({ jobs, onRefresh, mode }: {
  jobs: LetterJob[]
  onRefresh: () => void
  mode: 'per_letter' | 'batch'
}) {
  const { toast } = useApp()
  const [selected, setSelected] = useState<number | null>(jobs[0]?.id ?? null)
  const [busy, setBusy] = useState(false)
  const [queryRes, setQueryRes] = useState<JobQueryResult | null>(null)
  const [expected, setExpected] = useState('')
  const job = useMemo(() => jobs.find((j) => j.id === selected) ?? jobs[0] ?? null, [jobs, selected])

  useEffect(() => { if (job) setSelected(job.id) }, [jobs.length])  // eslint-disable-line

  if (!job) return null

  const run = async (fn: () => Promise<unknown>, done: () => void) => {
    setBusy(true)
    try { await fn(); done(); onRefresh() }
    catch (e) { toast('error', '设备操作被拒绝', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e)) }
    finally { setBusy(false) }
  }

  const acceptJob = () => run(() => api.post(`/api/letters/jobs/${job.id}/accept`),
    () => toast('success', `${job.job_no} 已被设备接受`, '已开启整作业 30 秒开机准备；该作业内单封取消只能停批待核'))
  const printSome = (count: number, jam?: number) => run(
    () => api.post(`/api/letters/jobs/${job.id}/print`, { count, jam_at_position: jam ?? null }),
    () => toast(jam ? 'warn' : 'success', jam ? `模拟卡纸：卡在第 ${jam} 封` : `已印 ${count} 封`,
      jam ? '回执可能丢失：请查询设备已印封号，确认边界后才能补印未印封号' : '已印封号已记录，可逐封追踪'))
  const stop = () => {
    const reason = window.prompt('停机原因（停整作业并核对已印范围）：', '停批核对已印范围')
    if (!reason) return
    run(() => api.post(`/api/letters/jobs/${job.id}/stop`, { reason }),
      () => toast('success', `${job.job_no} 已停机`, '已印照实、未印取消；待核取消申请已按真实范围给出最终结果'))
  }
  const query = () => run(async () => {
    const r = await api.get<JobQueryResult>(`/api/letters/jobs/${job.id}/query`)
    setQueryRes(r)
    setExpected(r.boundary.printed.join(','))
    return r
  }, () => toast('info', '已查询设备真实已印封号'))

  const recover = (action: 'verify' | 'reprint_unprinted' | 'reprint_all') => run(() => api.post(`/api/letters/jobs/${job.id}/recover`, {
    action, expected_printed_nos: expected.split(/[,，\s]+/).filter(Boolean),
  }), () => toast('success', action === 'reprint_unprinted' ? '已建立补印作业（仅未印封号）' : action === 'reprint_all' ? '已整批重发' : '已核对已印范围',
    '已印封号绝不被重发；无明确边界时拒绝整批重发'))

  const printed = job.items.filter((i) => i.status === 'printed').length
  return (
    <div>
      <div className="job-tabs">
        {jobs.map((j) => (
          <button key={j.id} className={`btn btn-sm ${j.id === (job?.id) ? 'btn-primary' : ''}`} onClick={() => { setSelected(j.id); setQueryRes(null) }}>
            {j.job_no} · {j.status === 'queued' ? '待接受' : j.status === 'completed' ? '已完成' : j.status === 'stopped' ? '已停机' : j.status === 'accepted' ? '已接受' : j.status}
          </button>
        ))}
      </div>
      <div className="flex gap-12 wrap items-center mt-12">
        <div className="small"><b>{job.job_no}</b>（{job.mode === 'batch' ? '合派' : '一封一作业'}）· 状态 <Badge meta={{
          label: job.status === 'accepted' ? '已接受·准备中' : job.status === 'printing' ? '打印中' : job.status === 'completed' ? '已完成' : job.status === 'stopped' ? '已停机' : job.status === 'queued' ? '待接受' : job.status,
          cls: job.status === 'completed' ? 'badge-green' : job.status === 'stopped' ? 'badge-amber' : job.status === 'accepted' ? 'badge-blue' : 'badge-gray',
        }} />
          <div className="muted">真实已印 <b>{printed}</b> / {job.items.length} 封 · 最后已印 {job.last_printed_no ?? '—'}</div>
          {job.blocked_reason && <div className="small" style={{ color: 'var(--amber)' }}>{job.blocked_reason}</div>}
          {job.stop_reason && <div className="small muted">停机：{job.stop_reason}</div>}
        </div>
        <div className="flex gap-6 wrap">
          {job.status === 'queued' && <button className="btn btn-primary btn-sm" disabled={busy} onClick={acceptJob}>设备接受整作业（准备 30s）</button>}
          {job.status === 'accepted' && <>
            <button className="btn btn-sm" disabled={busy} onClick={() => printSome(Math.min(1, job.items.length))}>印 1 封（2s）</button>
            <button className="btn btn-sm" disabled={busy} onClick={() => printSome(Math.min(job.items.length, 20))}>一次印 20 封</button>
            <button className="btn btn-sm" disabled={busy} onClick={() => printSome(job.items.length)}>印完本作业</button>
            <button className="btn btn-sm btn-danger" disabled={busy} onClick={() => {
              const n = Number(window.prompt('模拟卡纸：卡在第几封（其前封号会依次印出）', '7') || 0)
              if (n > 0) printSome(job.items.length, n)
            }}>模拟卡纸</button>
            <button className="btn btn-sm" disabled={busy} onClick={stop}>停整作业</button>
          </>}
          {job.status === 'stopped' && <>
            <button className="btn btn-sm" disabled={busy} onClick={query}>查询设备已印封号</button>
            <button className="btn btn-sm btn-success" disabled={busy || !expected} onClick={() => recover('reprint_unprinted')}>只补未印封号</button>
            <button className="btn btn-sm btn-danger" disabled={busy || !expected} onClick={() => recover('reprint_all')}>整批重发（仅当无已印）</button>
          </>}
        </div>
      </div>
      {queryRes && (
        <div className="device-query mt-12">
          <b>设备查询结果</b> · 虚拟时钟 {queryRes.device.virtual_seconds}s
          <div className="small mt-4">已印封号：{queryRes.boundary.printed.join('、') || '（无）'}</div>
          <div className="small">明确边界：最后已印 <b>{queryRes.boundary.last_printed_no ?? '（无）'}</b> · 下一未印 <b>{queryRes.boundary.next_not_printed_no ?? '（无）'}</b> · 边界确认 {queryRes.boundary.boundary_confirmed ? '是' : '否'}</div>
          <div className="field mt-8"><label>提交确认的已印封号（与设备记录一致才允许补印）</label>
            <input className="input" value={expected} onChange={(e) => setExpected(e.target.value)} placeholder="逗号分隔的已印信件号" /></div>
        </div>
      )}
      <div className="job-items">
        {job.items.map((i) => (
          <div key={i.position} className={`job-chip ${i.status} ${i.letter_no === job.last_printed_no ? 'last' : ''}`}
            title={`封号槽位 #${i.position} · ${i.letter_no} · ${i.status}`}>
            <span className="n">{i.position}</span>
            <span className="mono">{i.letter_no}</span>
            <span className="st">{itemStatusLabel(i.status)}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

function itemStatusLabel(s: string): string {
  return { queued: '待印', printed: '已印', not_printed: '未印', prior: '补印中', stopped: '已停' }[s] ?? s
}
