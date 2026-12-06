import React, { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import { useApp } from '../store'
import {
  type Letter, type LetterImport, type LetterManifest, type LetterOrder, type LetterOrderDetail,
  type LetterTemplate, fmtDateTime,
} from '../types'
import { Badge, Empty, Loading, Modal } from '../components/ui'
import { LetterJobs, LetterManifestModal, LetterPreviewThumb, LetterImportResult, LetterCostBar } from '../components/letters'

export default function LettersPage() {
  const { user, toast } = useApp()
  const isCustomer = user?.role === 'customer'
  const isPrepress = user?.role === 'prepress'
  const isWorkshop = user?.role === 'workshop'
  const isPacking = user?.role === 'packing'

  const [orders, setOrders] = useState<LetterOrder[]>([])
  const [templates, setTemplates] = useState<LetterTemplate[]>([])
  const [detail, setDetail] = useState<LetterOrderDetail | null>(null)
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [loading, setLoading] = useState(true)

  // 模板 / 签核
  const [createOpen, setCreateOpen] = useState(false)
  const [signOpen, setSignOpen] = useState(false)
  const [signTpl, setSignTpl] = useState<LetterTemplate | null>(null)
  const [signMapping, setSignMapping] = useState<Record<string, string>>({})
  const [signTitle, setSignTitle] = useState('')
  const [signBusy, setSignBusy] = useState(false)

  // 导入
  const [importOpen, setImportOpen] = useState(false)
  const [importBusy, setImportBusy] = useState(false)
  const [importResult, setImportResult] = useState<LetterImport | null>(null)

  // 清单
  const [manifestOpen, setManifestOpen] = useState(false)
  const [manifest, setManifest] = useState<LetterManifest | null>(null)
  const [manifestChecking, setManifestChecking] = useState(false)
  const [mode, setMode] = useState<'per_letter' | 'batch'>('per_letter')

  // 编辑单封
  const [editLetter, setEditLetter] = useState<Letter | null>(null)
  const [editAddress, setEditAddress] = useState('')

  const load = useCallback(async (keep?: number | null) => {
    setLoading(true)
    try {
      const [o, t] = await Promise.all([
        api.get<{ letter_orders: LetterOrder[] }>('/api/letters/orders'),
        api.get<{ templates: LetterTemplate[] }>('/api/letters/templates'),
      ])
      setOrders(o.letter_orders)
      setTemplates(t.templates)
      const sid = keep ?? selectedId
      if (sid) setDetail(await api.get<LetterOrderDetail>(`/api/letters/orders/${sid}`))
      else if (o.letter_orders.length) {
        const first = o.letter_orders[0].id
        setSelectedId(first)
        setDetail(await api.get<LetterOrderDetail>(`/api/letters/orders/${first}`))
      }
    } catch (e) {
      toast('error', '信件数据加载失败', e instanceof Error ? e.message : '')
    } finally {
      setLoading(false)
    }
  }, [selectedId, toast])

  useEffect(() => { void load() }, [])  // eslint-disable-line react-hooks/exhaustive-deps

  const openOrder = async (id: number) => {
    setSelectedId(id)
    try { setDetail(await api.get<LetterOrderDetail>(`/api/letters/orders/${id}`)) }
    catch (e) { toast('error', '信件订单加载失败', e instanceof Error ? e.message : '') }
  }

  const doSign = (tpl: LetterTemplate) => {
    setSignTpl(tpl)
    const m: Record<string, string> = {}
    // 默认把模板字段名直接映射到同名列（客户可改）
    tpl.fields.forEach((f) => { m[f.name] = f.name })
    setSignMapping(m)
    setSignTitle('客户个性化信件')
    setSignOpen(true)
  }

  const submitSign = async () => {
    if (!signTpl) return
    setSignBusy(true)
    try {
      const lo = await api.post<LetterOrder>(`/api/letters/templates/${signTpl.id}/sign`,
        { mapping: signMapping, letter_title: signTitle })
      toast('success', '模板与字段映射已签核', `已创建信件订单 ${lo.letter_order_no}，请导入 UTF-8 CSV 收件资料`)
      setSignOpen(false)
      await load(lo.id)
    } catch (e) {
      toast('error', '签核失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    } finally { setSignBusy(false) }
  }

  const submitImport = async (file: File) => {
    if (!detail) return
    setImportBusy(true); setImportResult(null)
    try {
      const fd = new FormData(); fd.append('csv', file)
      const res = await api.upload<LetterImport & { letters: Array<{ letter_no: string }>; row_count: number }>(
        `/api/letters/orders/${detail.id}/import`, fd)
      toast('success', `CSV 校验通过：${res.row_count} 封`, '已为每封生成唯一信件号与逐封预览，请核对清单')
      setImportResult({ ...res, status: 'validated' } as LetterImport)
      await load(detail.id)
    } catch (e) {
      const err = e instanceof ApiError ? e : null
      const body = (err?.extra ?? {}) as { errors?: LetterImport['errors']; warnings?: LetterImport['warnings'] }
      setImportResult({ errors: body.errors ?? [], warnings: body.warnings ?? [], status: 'rejected',
        row_count: 0, original_name: file.name, encoding: 'utf-8', csv_sha256: '', csv_file_id: 0,
        id: 0, created_at: '' } as LetterImport)
      toast('warn', 'CSV 校验未通过：已列错误，未生成任何信件', err ? err.message : String(e))
      await load(detail.id)
    } finally { setImportBusy(false) }
  }

  const handleManifestLoaded = (m: LetterManifest) => {
    setManifest(m)
    setManifestOpen(true)
  }

  const release = async (m: LetterManifest) => {
    try {
      const lo = await api.post<LetterOrder>(`/api/letters/orders/${detail!.id}/release`,
        { confirm_letter_nos: m.entries.map((e) => e.letter_no), manifest_sha256: m.manifest_sha256, dispatch_mode: mode })
      toast('success', '收件清单已核对放行', `授权绑定清单摘要 ${m.manifest_sha256.slice(0, 12)}…；生成 ${lo.letter_count} 封信件`)
      setManifestOpen(false)
      await load(detail!.id)
    } catch (e) {
      toast('error', '放行被拒绝', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const prepressCheck = async () => {
    if (!detail) return
    try {
      const r = await api.post<{ ok: boolean; letters_checked: number }>(`/api/letters/orders/${detail.id}/prepress-check`)
      toast('success', '生产核对通过', `逐封核对实际字段与预览摘要，共 ${r.letters_checked} 封；可派发作业`)
      await load(detail.id)
    } catch (e) {
      toast('error', '生产核对未通过', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const dispatch = async (next: boolean) => {
    if (!detail) return
    try {
      const r = await api.post<{ jobs: Array<{ job_no: string; letter_count: number }> }>(
        `/api/letters/orders/${detail.id}/${next ? 'dispatch-next' : 'dispatch'}`)
      if (!r.jobs.length) toast('info', '没有可派发的信件')
      else toast('success', '已派发信件作业', r.jobs.map((j) => `${j.job_no}（${j.letter_count} 封）`).join('、'))
      await load(detail.id)
    } catch (e) {
      toast('error', '派发被拒绝', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const revoke = async () => {
    if (!detail) return
    const reason = window.prompt('输入撤权原因（打印中撤权将停止新派发，并停整批待核已印范围）：', '客户要求停止新派发')
    if (!reason) return
    try {
      const r = await api.post<{ jobs: unknown[] }>(`/api/letters/orders/${detail.id}/revoke`, { reason })
      toast('success', '授权已撤销：停止新派发', `已停整批待核作业 ${r.jobs.length} 个`)
      await load(detail.id)
    } catch (e) {
      toast('error', '撤权失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const cancelLetter = async (lt: Letter) => {
    const reason = window.prompt(`对 ${lt.letter_no} 提出取消申请：`, '客户要求取消这一封')
    if (!reason) return
    try {
      const r = await api.post<{ status: string; message: string }>(`/api/letters/${lt.id}/cancel`, { reason })
      if (r.status === 'withdrawn') toast('success', '已撤销（该封尚未派发）', r.message)
      else toast('warn', '取消待核', r.message)
      await load(detail!.id)
    } catch (e) {
      toast('error', '取消申请被拒绝', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const submitEditAddress = async () => {
    if (!editLetter || !detail) return
    try {
      await api.post(`/api/letters/${editLetter.id}/update`, { values: { 邮寄地址: editAddress }, reason: '只修正这一行地址' })
      toast('success', '只修正这一行地址', '已重渲染该封预览并使旧授权失效；请重新核对受影响清单后再放行')
      setEditLetter(null)
      await load(detail.id)
    } catch (e) {
      toast('error', '地址修改失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const packingScan = async (lt: Letter) => {
    try {
      const entry = await api.get<{ address_label: string }>(`/api/letters/${lt.id}/packing-entry`)
      const label = window.prompt(`扫码：输入信件号（应为 ${lt.letter_no}）`, lt.letter_no)
      if (label == null) return
      const addr = window.prompt('再输入地址标签内容（与打印标签比对）', entry.address_label) ?? ''
      const r = await api.post<{ result: string; message: string }>(`/api/letters/${lt.id}/packing-scan`,
        { scan_letter_no: label.trim(), scan_address_label: addr.trim() })
      if (r.result === 'ok') toast('success', '扫码一致，装封完成', lt.letter_no)
      else toast('warn', '错封退回复核', r.message)
      await load(detail!.id)
    } catch (e) {
      toast('error', '扫码失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  const exportMine = async () => {
    if (!detail) return
    try {
      const r = await api.post<{ download_url: string; letter_count: number }>(`/api/letters/orders/${detail.id}/export`)
      window.open(r.download_url, '_blank')
      toast('success', '处理清单已导出', `${r.letter_count} 封的个人处理清单（仅您本人可下载）`)
    } catch (e) {
      toast('error', '导出失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    }
  }

  return (
    <div>
      <div className="clear-head">
        <h2>个性化信件</h2>
        <div className="hint" style={{ maxWidth: 760 }}>
          {isCustomer ? '签核已固定的模板与字段名 → 导入 UTF-8 CSV → 核对逐封实际字段与预览后才放行；'
            : isPrepress ? '制作/维护基础模板，放行后逐封核对待生产清单（与客户双重确认）；'
            : isWorkshop ? '派发有序封号作业；设备准备 30 秒、2 秒/封；卡纸后先查真实已印封号再补印；'
            : '逐封扫码信件号与地址标签，错封退回复核，绝不互换客户资料。'}
        </div>
      </div>

      <div className="letter-grid">
        <aside className="letter-sidebar">
          {isPrepress && (
            <button className="btn btn-primary btn-block mb-8" onClick={() => setCreateOpen(true)}>＋ 上传基础模板</button>
          )}
          {loading ? <Loading /> : orders.length === 0 ? <Empty icon="✉️" title="暂无信件订单" hint="印前上传模板，客户签核后导入收件资料" /> : (
            orders.map((o) => (
              <button key={o.id} onClick={() => openOrder(o.id)} className={`letter-order-item ${selectedId === o.id ? 'active' : ''}`}>
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                  <b className="mono small">{o.letter_order_no}</b>
                  <span className={`badge ${o.status === 'released' ? 'badge-green' : o.status === 'completed' ? 'badge-gray' : 'badge-amber'}`}>
                    {o.status === 'importing' ? '待导入' : o.status === 'released' ? (o.active_authorization ? '已放行' : '待核对放行') : o.status}
                  </span>
                </div>
                <div className="small muted ellipsis">{o.title}</div>
                <div className="small muted">{o.letter_count} 封 · {o.dispatch_mode === 'batch' ? '合派' : '一封一作业'}</div>
              </button>
            ))
          )}
          {isCustomer && templates.some((t) => t.signed) && (
            <div className="small muted mt-12">提示：模板签核已记录在案；点击右侧“核对清单”可重新确认。</div>
          )}
        </aside>

        <section className="letter-main">
          {!detail ? (
            <div className="card card-pad">
              <Empty icon="📨" title="选择左侧信件订单" hint={isPrepress ? '或先上传一张基础模板' : '等待印前上传模板并签核'} />
              {isCustomer && templates.length > 0 && (
                <div className="mt-16">
                  <div className="card-title mb-8">可签核的基础模板</div>
                  {templates.filter((t) => !t.customer_id && !t.signed).map((t) => (
                    <div key={t.id} className="letter-tpl-row">
                      <b>{t.title}</b>
                      <span className="small muted">{t.fields.map((f) => f.name).join(' / ')}</span>
                      <button className="btn btn-sm btn-primary" onClick={() => doSign(t)}>签核模板与字段映射</button>
                    </div>
                  ))}
                  {templates.filter((t) => !t.customer_id && !t.signed).length === 0 && (
                    <div className="small muted">全部模板已由客户签核。可在左侧信件订单中核对清单。</div>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div style={{ display: 'grid', gap: 14 }}>
              <div className="card card-pad">
                <div className="flex justify-between items-center wrap gap-8">
                  <div>
                    <h3>{detail.letter_order_no} · {detail.title}</h3>
                    <div className="small muted mt-4">
                      模板「{detail.template?.title}」· 签名 {detail.template?.template_hash.slice(0, 12)}… · {detail.letter_count} 封
                      {detail.active_authorization && <> · 授权清单 {detail.active_authorization.manifest_sha256.slice(0, 12)}…</>}
                    </div>
                    {detail.signoff && (
                      <div className="small mt-4">字段映射：{Object.entries(detail.mapping).map(([k, v]) => `${k}→${v}`).join(' · ')}</div>
                    )}
                  </div>
                  <div className="flex gap-6 wrap">
                    {isCustomer && detail.letters.length > 0 && (
                      <button className="btn btn-primary btn-sm" onClick={async () => {
                        const m = await api.get<LetterManifest>(`/api/letters/orders/${detail.id}/manifest`)
                        handleManifestLoaded(m)
                      }}>核对逐封清单并放行</button>
                    )}
                    {isPrepress && detail.status === 'released' && (
                      <button className="btn btn-sm" onClick={prepressCheck}>🔎 生产核对（双重确认）</button>
                    )}
                    {(isWorkshop || isPrepress) && detail.status === 'released' && detail.active_authorization && (
                      <>
                        <button className="btn btn-sm" onClick={() => dispatch(true)}>▶ 派下一作业</button>
                        <button className="btn btn-sm" onClick={() => dispatch(false)}>派全部计划</button>
                        <button className="btn btn-sm btn-danger" onClick={revoke}>⏹ 撤权停派发</button>
                      </>
                    )}
                    {isCustomer && detail.letters.length > 0 && (
                      <button className="btn btn-sm" onClick={exportMine}>⇩ 导出我的处理清单</button>
                    )}
                    {isWorkshop && detail.jobs.length > 0 && (
                      <button className="btn btn-sm" onClick={() => openOrder(detail.id)}>刷新作业</button>
                    )}
                  </div>
                </div>
                <div className="mt-12"><LetterCostBar estimate={detail.cost_estimate} /></div>
                {detail.status !== 'cancelled' && isCustomer && (
                  <div className="mt-12" style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                    <button className="btn btn-primary btn-sm" onClick={() => setImportOpen(true)}>⬆ 导入 UTF-8 CSV 收件资料</button>
                    <span className="small muted">重新导入会追加行号并使当前授权失效；须重新核对受影响清单后才可再次放行。</span>
                  </div>
                )}
                {isCustomer && detail.letters.length > 0 && (
                  <div className="small muted mt-8">只修正一行地址可用每封信后的“改地址”；保存后旧授权失效，需重新核对受影响清单再放行。</div>
                )}
              </div>

              {/* 作业与设备 */}
              {detail.jobs.length > 0 && (isWorkshop || isPrepress) && (
                <div className="card card-pad">
                  <div className="card-title mb-12">🖨️ 有序封号作业与设备模拟（准备 30 秒，2 秒/封）</div>
                  <LetterJobs jobs={detail.jobs} onRefresh={() => openOrder(detail.id)} mode={detail.dispatch_mode} />
                </div>
              )}

              {/* 信件列表 */}
              <div className="card card-pad">
                <div className="card-title mb-12">✉️ 逐封清单（按收件人可查预览/冻结原因/取消待核/真实已印）</div>
                {detail.letters.length === 0 ? <Empty icon="✉️" title="尚无收件资料" hint="客户导入通过校验的 CSV 后才会生成信件" /> : (
                  <div className="table-wrap">
                    <table className="data">
                      <thead>
                        <tr><th>信件号/行号</th><th>预览</th><th>姓名</th><th>邮寄地址</th><th>状态</th><th>取消</th><th>操作</th></tr>
                      </thead>
                      <tbody>
                        {detail.letters.slice(0, 200).map((lt) => (
                          <tr key={lt.id}>
                            <td className="mono small"><b>{lt.letter_no}</b><div className="muted">行 {lt.row_no}</div></td>
                            <td><LetterPreviewThumb letter={lt} /></td>
                            <td className="small">{lt.values['姓名'] ?? '—'}</td>
                            <td className="small" style={{ maxWidth: 260 }}><span className="ellipsis" style={{ display: 'block' }}>{lt.values['邮寄地址'] ?? '—'}</span>
                              {lt.values['备注'] && <span className="muted" style={{ display: 'block' }}>备注：{lt.values['备注']}</span>}</td>
                            <td><span className="badge badge-gray">{letterStatusLabel(lt.status)}</span>
                              {lt.frozen_reason && <div className="small" style={{ color: 'var(--amber)', marginTop: 4 }}>{lt.frozen_reason}</div>}
                              {lt.job && <div className="small muted">{lt.job.job_no}</div>}</td>
                            <td className="small">
                              {lt.cancel ? (
                                <>
                                  <Badge meta={cancelMeta(lt.cancel.status, lt.cancel.outcome)} />
                                  <div className="muted">{lt.cancel.outcome ? cancelOutcomeLabel(lt.cancel.outcome) : '待核'}</div>
                                </>
                              ) : <span className="muted">—</span>}
                            </td>
                            <td>
                              <div className="flex gap-4 wrap">
                                {isCustomer && detail.status !== 'cancelled' && lt.status !== 'cancelled' && (
                                  <button className="btn btn-sm" onClick={() => { setEditLetter(lt); setEditAddress(lt.values['邮寄地址'] ?? '') }}>改地址</button>
                                )}
                                {isCustomer && !['printed', 'packed', 'cancelled'].includes(lt.status) && (
                                  <button className="btn btn-sm btn-danger" onClick={() => cancelLetter(lt)}>取消</button>
                                )}
                                {isPacking && (lt.status === 'printed' || lt.status === 'packing_error') && (
                                  <button className="btn btn-sm btn-success" onClick={() => packingScan(lt)}>扫码装封</button>
                                )}
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* 导入历史 */}
              {detail.last_import && (
                <div className="card card-pad">
                  <div className="card-title mb-8">最近一次导入</div>
                  <LetterImportResult imp={detail.last_import} />
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* 上传模板 */}
      <TemplateCreateModal open={createOpen} onClose={() => setCreateOpen(false)} onDone={async (tpl) => {
        toast('success', '模板已上传并待客户签核', `${tpl.title}：字段 ${tpl.fields.map((f) => f.name).join('/')}`)
        setCreateOpen(false)
        await load()
      }} />

      {/* 签核 */}
      <Modal open={signOpen} onClose={() => setSignOpen(false)} wide
        title={`签核基础模板 · ${signTpl?.title ?? ''}`}
        footer={<>
          <button className="btn" onClick={() => setSignOpen(false)}>取消</button>
          <button className="btn btn-primary" disabled={signBusy} onClick={submitSign}>{signBusy ? '签核中…' : '确认签核并创建信件订单'}</button>
        </>}>
        {signTpl && <>
          <div className="small muted mb-8">模板签名 {signTpl.template_hash.slice(0, 16)}…（底图 SHA-256 + 字段定义）；签核后导入的 CSV 表头必须与映射一致。</div>
          {signTpl.base_file && <img src={`${signTpl.base_file.preview_url}`} alt="模板底图" style={{ maxWidth: 260, border: '1px solid var(--line)', borderRadius: 8, display: 'block', marginBottom: 10 }} />}
          <div className="field"><label>信件订单标题</label>
            <input className="input" value={signTitle} onChange={(e) => setSignTitle(e.target.value)} /></div>
          <div className="field"><label>字段映射（CSV 表头 → 模板字段，必填字段都要有来源）</label>
            {signTpl.fields.map((f) => (
              <div key={f.name} className="flex gap-8 mb-6 items-center">
                <span style={{ width: 110 }}><b>{f.label}</b>{f.required && <span className="badge badge-amber" style={{ marginLeft: 4 }}>必填</span>}</span>
                <input className="input" placeholder={`CSV 表头名（例：${f.name}）`} value={signMapping[f.name] ?? ''}
                  onChange={(e) => setSignMapping({ ...signMapping, [f.name]: e.target.value })} style={{ flex: 1 }} />
              </div>
            ))}
          </div>
        </>}
      </Modal>

      {/* 导入 CSV */}
      <Modal open={importOpen} onClose={() => setImportOpen(false)} wide title={`导入收件资料 · ${detail?.letter_order_no ?? ''}`}
        footer={<button className="btn" onClick={() => setImportOpen(false)}>关闭</button>}>
        <div className="small muted mb-8">仅接受 UTF-8（可带 BOM）；首行为表头，必须与已签核映射一致；电话/邮编按文本保留前导零；缺必填/未知字段/重复行号会先列错误且不生成信件。</div>
        <input className="input" type="file" accept=".csv,text/csv" disabled={importBusy}
          onChange={(e) => { const f = e.target.files?.[0]; if (f) void submitImport(f) }} />
        {importBusy && <div className="small mt-8">校验中…</div>}
        {importResult && <div className="mt-12"><LetterImportResult imp={importResult} /></div>}
      </Modal>

      <LetterManifestModal open={manifestOpen} manifest={manifest} mode={mode}
        setMode={setMode} onClose={() => setManifestOpen(false)} onRelease={release} />

      <Modal open={!!editLetter} onClose={() => setEditLetter(null)} title={`只修正一行地址 · ${editLetter?.letter_no ?? ''}`}
        footer={<><button className="btn" onClick={() => setEditLetter(null)}>取消</button>
          <button className="btn btn-primary" onClick={submitEditAddress}>保存并重渲染预览</button></>}>
        <div className="field"><label>邮寄地址</label>
          <textarea className="input" value={editAddress} onChange={(e) => setEditAddress(e.target.value)} /></div>
        <div className="hint">保存后该封预览摘要变化，旧授权立即失效；需重新核对受影响清单并放行。</div>
      </Modal>
    </div>
  )
}

// -------------------------------------------------------------------------
// 模板上传弹窗（含可视字段布局）
// -------------------------------------------------------------------------
function TemplateCreateModal({ open, onClose, onDone }: { open: boolean; onClose: () => void; onDone: (t: LetterTemplate) => void }) {
  const [title, setTitle] = useState('客户感谢信模板')
  const [fields, setFields] = useState([
    { name: '姓名', label: '姓名', x: 90, y: 300, w: 620, h: 84, size: 42, required: true },
    { name: '邮寄地址', label: '邮寄地址', x: 90, y: 610, w: 620, h: 170, size: 30, required: true },
    { name: '备注', label: '备注', x: 90, y: 820, w: 620, h: 110, size: 26, required: false },
  ])
  const [busy, setBusy] = useState(false)
  const [file, setFile] = useState<File | null>(null)
  const { toast } = useApp()
  const submit = async () => {
    if (!file) { toast('warn', '请选择 PNG 底图'); return }
    setBusy(true)
    try {
      const fd = new FormData()
      fd.append('title', title)
      fd.append('base', file)
      fd.append('fields_json', JSON.stringify(fields.map((f) => ({
        name: f.name, label: f.label, box: { x: f.x, y: f.y, w: f.w, h: f.h }, font_size: f.size, required: f.required,
      }))))
      const tpl = await api.upload<LetterTemplate>('/api/letters/templates', fd)
      onDone(tpl)
    } catch (e) {
      toast('error', '模板上传失败', e instanceof ApiError ? `${e.code} · ${e.message}` : String(e))
    } finally { setBusy(false) }
  }
  return (
    <Modal open={open} onClose={onClose} wide title="上传基础信件模板（PNG 底图 + 明确字段名的文字框）"
      footer={<><button className="btn" onClick={onClose}>取消</button>
        <button className="btn btn-primary" disabled={busy} onClick={submit}>{busy ? '上传中…' : '上传模板（待客户签核）'}</button></>}>
      <div className="field"><label>模板标题</label><input className="input" value={title} onChange={(e) => setTitle(e.target.value)} /></div>
      <div className="field"><label>PNG 底图（不含收件人数据）</label>
        <input className="input" type="file" accept="image/png" onChange={(e) => setFile(e.target.files?.[0] ?? null)} /></div>
      <div className="field"><label>字段名与文字框（笛卡尔坐标基于 800×1131 底图）</label>
        {fields.map((f, i) => (
          <div key={i} className="letter-field-row">
            <input className="input" value={f.name} placeholder="字段名" onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, name: e.target.value } : x))} />
            <input className="input" type="number" value={f.x} onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, x: +e.target.value } : x))} />
            <input className="input" type="number" value={f.y} onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, y: +e.target.value } : x))} />
            <input className="input" type="number" value={f.w} onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, w: +e.target.value } : x))} />
            <input className="input" type="number" value={f.h} onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, h: +e.target.value } : x))} />
            <label className="small"><input type="checkbox" checked={f.required} onChange={(e) => setFields(fields.map((x, j) => j === i ? { ...x, required: e.target.checked } : x))} /> 必填</label>
          </div>
        ))}
        <div className="small muted mt-4">列顺序：字段名 / x / y / 宽 / 高</div>
      </div>
    </Modal>
  )
}

// -------------------------------------------------------------------------
function letterStatusLabel(s: string): string {
  const m: Record<string, string> = {
    ready: '已校验待派发', queued: '已派发待设备接受', printing: '打印中', printed: '已真实印出',
    cancel_pending: '取消待核', cancelled: '已取消', stopped: '已停工待核', packed: '已装封',
    packing_error: '错封待复核', dispatch_requested: '派发中', prior: '补印中',
  }
  return m[s] ?? s
}

function cancelMeta(status: string, outcome: string): { label: string; cls: string } {
  if (status === 'pending') return { label: '待核', cls: 'badge-amber' }
  if (status === 'withdrawn' || outcome === 'withdrawn') return { label: '已撤销', cls: 'badge-green' }
  if (outcome === 'stopped_not_printed') return { label: '停机未印', cls: 'badge-green' }
  if (outcome === 'printed_before_request' || outcome === 'stopped_printed') return { label: '已印不可撤', cls: 'badge-red' }
  return { label: outcome || '已处理', cls: 'badge-gray' }
}

function cancelOutcomeLabel(o: string): string {
  return {
    withdrawn: '未派发，撤销成功', stopped_not_printed: '停机后确认未印，取消生效',
    stopped_printed: '停机前已实际印出', printed_before_request: '申请前已开始打印',
  }[o] ?? o
}
