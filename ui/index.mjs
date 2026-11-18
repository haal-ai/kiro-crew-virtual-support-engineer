import { useState, useEffect, useCallback, useRef } from 'react'
import { jsx as _jsx, jsxs as _jsxs } from 'react/jsx-runtime'

// Kiro Crew app UI for 'virtual-support-engineer'.
// Convention (mirrors confluence-publisher/ui/index.mjs): one ESM bundle whose
// DEFAULT EXPORT is a React function component (the AppHost renders it and passes
// React props, not a DOM node), built with react/jsx-runtime calls (no JSX build
// step), talking to the app's own backend under /api/apps/<name>. The four pages
// (Channels, Review, Knowledge, Stats) are tabs inside that one component, because
// the template ships a single ui/index.mjs rather than one file per page.

const API = '/api/apps/virtual-support-engineer'

// Theme tokens only. Every one of these is defined by every dashboard theme
// (light and dark variants), so no hex fallback is needed and none is used:
// a hardcoded fallback would paint a dark colour into a light theme.
const C = {
  accent: 'var(--accent)',
  accentFg: 'var(--accent-fg)',
  bg: 'var(--bg)',
  card: 'var(--card)',
  border: 'var(--border)',
  text: 'var(--text)',
  strong: 'var(--text-strong)',
  muted: 'var(--muted)',
  ok: 'var(--ok)',
  warn: 'var(--warn)',
  danger: 'var(--danger)',
  info: 'var(--info)',
}
// Translucent tint of a theme colour, so pill backgrounds track the theme too.
const tint = (v, pct = 16) => `color-mix(in srgb, ${v} ${pct}%, transparent)`

function pill(color) {
  return { background: tint(color), color, padding: '2px 8px', borderRadius: '9999px', fontSize: '10px', fontWeight: 600, whiteSpace: 'nowrap', display: 'inline-block' }
}
// Filled buttons always use --accent/--accent-fg (a defined pair in every theme);
// a coloured variant (e.g. danger) is outline-only so its text never needs a
// per-colour foreground token that some themes do not define.
const btn = (primary, color = C.accent) => ({
  background: primary ? C.accent : 'transparent', color: primary ? C.accentFg : color,
  border: `1px solid ${primary ? C.accent : color}`, padding: '5px 14px', borderRadius: '8px',
  fontSize: '13px', fontWeight: 500, cursor: 'pointer', whiteSpace: 'nowrap',
})
const inputStyle = { background: C.bg, color: C.text, border: `1px solid ${C.border}`, borderRadius: '6px', padding: '6px 10px', fontSize: '13px', width: '100%', boxSizing: 'border-box' }
const cardStyle = { background: C.card, border: `1px solid ${C.border}`, borderRadius: '6px', padding: '14px', marginBottom: '12px' }
const sectionTitle = { fontSize: '13px', fontWeight: 600, color: C.accent, marginBottom: '8px' }
const th = { textAlign: 'left', padding: '6px 8px', borderBottom: `1px solid ${C.border}`, color: C.muted, fontWeight: 500 }
const td = { padding: '6px 8px', borderBottom: `1px solid ${C.border}`, verticalAlign: 'top' }
const labelStyle = { fontSize: '12px', color: C.muted }
const hint = { fontSize: '11px', color: C.muted }

// ── backend access ──
// Every call goes through here so a network error, a non-2xx status and a
// {ok:false,error} body all surface the same way: {ok:false, error}.
async function api(path, { method = 'GET', body } = {}) {
  try {
    const init = { method }
    if (body !== undefined) { init.headers = { 'Content-Type': 'application/json' }; init.body = JSON.stringify(body) }
    const r = await fetch(`${API}${path}`, init)
    const raw = await r.text()
    let data = null
    try { data = raw ? JSON.parse(raw) : null } catch { data = null }
    const ok = r.ok && !(data && typeof data === 'object' && data.ok === false)
    const error = ok ? '' : ((data && (data.error || data.message)) || `HTTP ${r.status}`)
    return { ok, status: r.status, data, error }
  } catch (e) {
    return { ok: false, status: 0, data: null, error: (e && e.message) || String(e) }
  }
}

// Routes may answer with a bare array or wrap it ({channels:[...]}, {items:[...]}).
function listOf(data, key) {
  if (Array.isArray(data)) return data
  if (data && Array.isArray(data[key])) return data[key]
  if (data && Array.isArray(data.items)) return data.items
  return []
}

// supported_versions is a TEXT column: accept a JSON list, a comma string or an array.
function asList(v) {
  if (Array.isArray(v)) return v.map(String)
  if (v == null || v === '') return []
  const s = String(v).trim()
  if (s.startsWith('[')) { try { const p = JSON.parse(s); if (Array.isArray(p)) return p.map(String) } catch { /* fall through */ } }
  return s.split(',').map(x => x.trim()).filter(Boolean)
}

const shortTime = (t) => (t ? String(t).replace('T', ' ').slice(0, 16) : '—')
const isHttpUrl = (s) => /^https?:\/\//i.test(String(s || ''))

const STATUS_COLOR = {
  queued: C.muted, classified: C.info, retrieved: C.info, drafted: C.accent, review: C.accent,
  unparsed: C.warn, approved: C.ok, posted: C.ok, rejected: C.danger, escalated: C.danger,
}
const MODE_COLOR = { shadow: C.muted, review: C.accent, auto: C.warn }

function Notice({ text, kind }) {
  if (!text) return null
  const color = kind === 'error' ? C.danger : kind === 'ok' ? C.ok : C.muted
  return _jsx('div', { style: { ...cardStyle, borderColor: color, color, fontSize: '12px', padding: '8px 12px' }, children: text })
}

// ═══════════════════════════ Channels ═══════════════════════════
// Same default as backend/routes.py DEFAULT_DISCLOSURE (used when a channel has none).
const DEFAULT_DISCLOSURE = 'Kiro Crew Support Engineer (AI assistant)'
const DEFAULT_THRESHOLD = 0.8
const MAX_DISCLOSURE = 200
const EMPTY_CHANNEL = {
  teams_link: '', name: '', product: '', mode: 'shadow', supported_versions: '', default_version: '',
  model: '', disclosure: '', sharepoint_url: '', auto_threshold: '', pack_id: '',
}

// Mirrors parse_teams_link in backend/routes.py, for the live preview only (the
// backend checks again). null for an empty field, {error} or {team_id, thread_id, name}.
function parseTeamsLink(url) {
  const s = String(url || '').trim()
  if (!s) return null
  let u
  try { u = new URL(s) } catch { return { error: 'this is not a link' } }
  if (u.protocol !== 'https:' || u.hostname.toLowerCase() !== 'teams.microsoft.com') return { error: 'not a Teams link: it must start with https://teams.microsoft.com/l/channel/' }
  const seg = u.pathname.split('/')
  if (seg.length === 6 && seg[5] === '') seg.pop()
  if (seg.length !== 5 || seg[1] !== 'l' || seg[2] !== 'channel') return { error: 'not a channel link: in Teams use "Get link to channel" on the channel' }
  let thread, name
  try { thread = decodeURIComponent(seg[3]).trim(); name = decodeURIComponent(seg[4]).trim() } catch { return { error: 'the link is not encoded correctly' } }
  if (!/^19:[^\s/@]+@thread\.(tacv2|skype)$/.test(thread)) return { error: 'the link has no valid channel id (19:…@thread.tacv2)' }
  if (!name) return { error: 'the link has no channel name' }
  const team = (u.searchParams.get('groupId') || '').trim()
  if (!team) return { error: 'the link has no groupId (the team id); copy it again with "Get link to channel"' }
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(team)) return { error: 'the groupId is not a team id' }
  return { team_id: team, thread_id: thread, name }
}

// '' when the SharePoint folder URL is empty or looks right, else what is wrong.
function sharepointProblem(url) {
  const s = String(url || '').trim()
  if (!s) return ''
  if (/\s/.test(s)) return 'the URL must not contain spaces (copy it from the browser address bar)'
  let u
  try { u = new URL(s) } catch { return 'this is not a link' }
  const host = u.hostname.toLowerCase()
  if (u.protocol !== 'https:' || !host.endsWith('.sharepoint.com') || host.length <= '.sharepoint.com'.length) return 'it must be an https link on a host ending in .sharepoint.com'
  return ''
}

function formFromChannel(ch) {
  return {
    teams_link: '', name: ch.name || '', product: ch.product || '', mode: ch.mode || 'shadow',
    supported_versions: asList(ch.supported_versions).join(', '), default_version: ch.default_version || '',
    model: ch.model || '', disclosure: ch.disclosure || '', sharepoint_url: ch.sharepoint_url || '',
    auto_threshold: ch.auto_threshold == null ? '' : String(ch.auto_threshold),
    pack_id: ch.pack_id || '',
  }
}

// The POST/PATCH body for a form, or {error}. An empty field is sent as '' (stored as NULL).
function channelBody(form, editing) {
  const f = Object.fromEntries(Object.entries(form).map(([k, v]) => [k, String(v ?? '').trim()]))
  const link = parseTeamsLink(f.teams_link)
  if (link && link.error) return { error: `Teams channel link: ${link.error}.` }
  if (!editing && !link) return { error: 'Paste the Teams channel link (in Teams: … next to the channel, then "Get link to channel").' }
  if (!f.product) return { error: 'Product is required.' }
  const supported = asList(f.supported_versions)
  if (f.default_version && supported.length && !supported.includes(f.default_version)) return { error: 'The default version must be one of the supported versions.' }
  if (f.disclosure.length > MAX_DISCLOSURE) return { error: `The AI sentence is ${f.disclosure.length} characters; the maximum is ${MAX_DISCLOSURE}.` }
  const sp = sharepointProblem(f.sharepoint_url)
  if (sp) return { error: `SharePoint folder URL: ${sp}.` }
  let threshold = ''
  if (f.auto_threshold !== '') {
    threshold = Number(f.auto_threshold)
    if (!(threshold >= 0.5 && threshold <= 1)) return { error: 'The auto threshold must be a number from 0.5 to 1.0.' }
  }
  const body = {
    name: f.name, product: f.product, mode: f.mode, supported_versions: supported, default_version: f.default_version,
    model: f.model, disclosure: f.disclosure, sharepoint_url: f.sharepoint_url, auto_threshold: threshold,
    pack_id: f.pack_id,
  }
  if (link) body.teams_link = f.teams_link
  return { body }
}

const fieldRow = { display: 'grid', gridTemplateColumns: '170px 1fr', gap: '4px 12px', alignItems: 'start', marginBottom: '8px' }
const mono = { fontFamily: 'var(--mono)', fontSize: '11px', wordBreak: 'break-all' }

function Field({ id, label, help, children }) {
  return _jsxs('div', { style: fieldRow, children: [
    _jsx('label', { style: { ...labelStyle, paddingTop: '6px' }, htmlFor: id, children: label }),
    _jsxs('div', { children: [children, help ? _jsx('div', { style: { ...hint, marginTop: '3px' }, children: help }) : null] }),
  ] })
}

const modelLabel = (m) => (m.rate_multiplier != null ? `${m.id} · ${m.rate_multiplier}x` : m.id)

// The add form (channel = null) and the Edit form of one channel: the same fields.
function ChannelForm({ channel, models, versions, packs, setNote, onDone, onCancel }) {
  const editing = !!channel
  const [form, setForm] = useState(() => (editing ? formFromChannel(channel) : EMPTY_CHANNEL))
  const [busy, setBusy] = useState(false)
  const [spCheck, setSpCheck] = useState(null)   // {busy} | {ok, text, url}
  const set = (k) => (e) => { setForm({ ...form, [k]: e.target.value }); if (k === 'sharepoint_url') setSpCheck(null) }
  const idp = editing ? `vse-ch${channel.id}` : 'vse-new'
  const link = parseTeamsLink(form.teams_link)

  const product = form.product.trim()
  const productVersions = versions.filter(v => !product || String(v.product || '') === product)
  const products = [...new Set(versions.map(v => String(v.product || '')).filter(Boolean))]

  const modelList = models.models || []
  const modelOptions = [
    { value: '', label: 'Agent default' },
    ...modelList.map(m => ({ value: m.id, label: modelLabel(m) })),
  ]
  if (form.model && !modelList.some(m => m.id === form.model)) modelOptions.push({ value: form.model, label: `${form.model} (not in the model list)` })
  const modelHelp = models.loading ? 'Loading the model list…'
    : models.error ? `Model list ${modelList.length ? 'may be out of date' : 'unavailable'}: ${models.error}`
      : 'The cost multiplier is per credit; the agent default is the model set in the answer agent.'

  const sentence = form.disclosure.trim() || DEFAULT_DISCLOSURE

  const packList = (packs && packs.items) || []
  const packOptions = [
    { value: '', label: '— none (channel will escalate until a pack is set) —' },
    ...packList.map(p => ({ value: p.pack_id,
      label: p.ok ? `${p.pack_id} (${p.product} ${p.product_version})` : `${p.pack_id} — not valid (fix in Settings)` })),
  ]
  if (form.pack_id && !packList.some(p => p.pack_id === form.pack_id)) packOptions.push({ value: form.pack_id, label: `${form.pack_id} (not registered)` })
  const packHelp = (packs && packs.loading) ? 'Loading registered packs…'
    : packList.length ? 'Pick a pack registered in the Knowledge tab → Knowledge packs. The channel answers from it; its version is the Default version above.'
      : 'No packs are registered. Add one in the Knowledge tab → Knowledge packs first, or the channel will escalate every question.'

  async function checkSharepoint() {
    const url = form.sharepoint_url.trim()
    const problem = url ? sharepointProblem(url) : 'enter a SharePoint folder URL first'
    if (problem) { setSpCheck({ ok: false, text: `Not checked: ${problem}.` }); return }
    setSpCheck({ busy: true, text: 'Checking the folder…' })
    const path = editing ? `/channels/${encodeURIComponent(channel.id)}/check-sharepoint` : '/sharepoint/check'
    const r = await api(path, { method: 'POST', body: { sharepoint_url: url } })
    if (r.ok && r.data && r.data.ok) setSpCheck({ ok: true, text: 'Folder found.', url: r.data.web_url })
    else setSpCheck({ ok: false, text: `Check failed: ${(r.data && r.data.error) || r.error}` })
  }

  async function save() {
    const { body, error } = channelBody(form, editing)
    if (error) { setNote({ text: error, kind: 'error' }); return }
    setBusy(true)
    const r = editing
      ? await api(`/channels/${encodeURIComponent(channel.id)}`, { method: 'PATCH', body })
      : await api('/channels', { method: 'POST', body })
    setBusy(false)
    if (!r.ok) { setNote({ text: `Could not ${editing ? 'save' : 'add'} the channel: ${r.error}`, kind: 'error' }); return }
    const ch = (r.data && r.data.channel) || {}
    setNote({ text: editing ? `Channel #${channel.id} saved.` : `Channel added: ${ch.name || ch.product || 'new channel'}.`, kind: 'ok' })
    if (!editing) setForm({ ...EMPTY_CHANNEL, mode: form.mode })
    setSpCheck(null)
    onDone()
  }

  const linkHelp = link === null
    ? (editing ? `Leave empty to keep the current channel (team ${channel.team_id || '—'}, thread ${channel.thread_id || '—'}).` : 'In Teams: … next to the channel, then "Get link to channel", then Copy.')
    : link.error
      ? _jsx('span', { style: { color: C.danger }, children: link.error })
      : _jsxs('span', { children: ['Channel ', _jsx('b', { children: link.name }), ' · team ', _jsx('span', { style: mono, children: link.team_id }), ' · thread ', _jsx('span', { style: mono, children: link.thread_id })] })

  const spHelp = spCheck
    ? _jsxs('span', { style: { color: spCheck.busy ? C.muted : spCheck.ok ? C.ok : C.danger }, children: [
        spCheck.text,
        spCheck.url && isHttpUrl(spCheck.url) ? _jsxs('span', { children: [' ', _jsx('a', { href: spCheck.url, target: '_blank', rel: 'noreferrer noopener', style: { color: C.accent }, children: 'Open it' })] }) : null,
      ] })
    : 'Files an answer proposes are uploaded here when it is posted. Leave empty for no uploads.'

  const thresholdHelp = `Auto mode posts an answer only when its confidence is at least this (empty = ${DEFAULT_THRESHOLD}).`

  return _jsxs('div', { children: [
    _jsx(Field, { id: `${idp}-link`, label: 'Teams channel link', help: linkHelp, children:
      _jsx('input', { id: `${idp}-link`, style: inputStyle, placeholder: 'https://teams.microsoft.com/l/channel/19%3A…%40thread.tacv2/…?groupId=…', value: form.teams_link, onChange: set('teams_link') }) }),
    _jsx(Field, { id: `${idp}-name`, label: 'Name', help: editing ? '' : 'Empty = the channel name from the link.', children:
      _jsx('input', { id: `${idp}-name`, style: inputStyle, maxLength: 200, placeholder: (link && !link.error && link.name) || 'display name', value: form.name, onChange: set('name') }) }),
    _jsx(Field, { id: `${idp}-product`, label: 'Product', children:
      _jsx('input', { id: `${idp}-product`, style: inputStyle, list: `${idp}-products`, placeholder: 'product this channel supports', value: form.product, onChange: set('product') }) }),
    _jsx(Field, { id: `${idp}-mode`, label: 'Mode', help: 'shadow: draft and log only, nothing is posted. review: drafts wait in the Review tab for approval. auto: answers are posted without human review.', children:
      _jsx('select', { id: `${idp}-mode`, style: inputStyle, value: form.mode, onChange: set('mode'), children: ['shadow', 'review', 'auto'].map(m => _jsx('option', { value: m, children: m }, m)) }) }),
    _jsx(Field, { id: `${idp}-supported`, label: 'Supported versions', children:
      _jsx('input', { id: `${idp}-supported`, style: inputStyle, placeholder: 'comma-separated, e.g. 0.9.0, 1.0.0', value: form.supported_versions, onChange: set('supported_versions') }) }),
    _jsx(Field, { id: `${idp}-default`, label: 'Default version', children:
      _jsx('input', { id: `${idp}-default`, style: inputStyle, list: `${idp}-versions`, placeholder: 'used when the asker does not say', value: form.default_version, onChange: set('default_version') }) }),
    _jsx(Field, { id: `${idp}-pack`, label: 'Knowledge pack', help: packHelp, children:
      _jsx('select', { id: `${idp}-pack`, style: inputStyle, value: form.pack_id, onChange: set('pack_id'), children: packOptions.map(o => _jsx('option', { value: o.value, children: o.label }, o.value || 'none')) }) }),
    _jsx(Field, { id: `${idp}-model`, label: 'Model', help: modelHelp, children:
      _jsx('select', { id: `${idp}-model`, style: inputStyle, value: form.model, onChange: set('model'), children: modelOptions.map(o => _jsx('option', { value: o.value, children: o.label }, o.value || 'default')) }) }),
    _jsx(Field, { id: `${idp}-disclosure`, label: 'AI sentence', help: _jsxs('span', { children: [
        `Says that an AI agent is answering (${form.disclosure.trim().length}/${MAX_DISCLOSURE}). Last line of each reply:`,
        _jsx('div', { style: { ...mono, fontSize: '12px', color: C.text, background: C.bg, border: `1px dashed ${C.border}`, borderRadius: '6px', padding: '6px 10px', marginTop: '4px' }, children: `-- ${sentence}` }),
      ] }), children:
      _jsx('input', { id: `${idp}-disclosure`, style: inputStyle, maxLength: MAX_DISCLOSURE, placeholder: DEFAULT_DISCLOSURE, value: form.disclosure, onChange: set('disclosure') }) }),
    _jsx(Field, { id: `${idp}-sharepoint`, label: 'SharePoint folder URL', help: spHelp, children:
      _jsxs('div', { style: { display: 'flex', gap: '8px' }, children: [
        _jsx('input', { id: `${idp}-sharepoint`, style: inputStyle, placeholder: 'https://<tenant>.sharepoint.com/sites/…/Shared%20Documents/…', value: form.sharepoint_url, onChange: set('sharepoint_url') }),
        _jsx('button', { style: btn(false), disabled: !!(spCheck && spCheck.busy), onClick: checkSharepoint, title: 'check that the folder exists and can be reached', children: spCheck && spCheck.busy ? 'Checking…' : 'Check' }),
      ] }) }),
    _jsx(Field, { id: `${idp}-threshold`, label: 'Auto threshold', help: thresholdHelp, children:
      _jsx('input', { id: `${idp}-threshold`, type: 'number', min: 0.5, max: 1, step: 0.05, style: { ...inputStyle, width: '120px' }, placeholder: String(DEFAULT_THRESHOLD), value: form.auto_threshold, onChange: set('auto_threshold') }) }),
    _jsx('datalist', { id: `${idp}-products`, children: products.map(p => _jsx('option', { value: p }, p)) }),
    _jsx('datalist', { id: `${idp}-versions`, children: productVersions.map((v, i) => _jsx('option', { value: String(v.version || '') }, `${v.product}-${v.version}-${i}`)) }),
    _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '10px' }, children: [
      _jsx('button', { style: btn(true), disabled: busy, onClick: save, children: busy ? 'Saving…' : editing ? 'Save changes' : 'Add channel' }),
      editing
        ? _jsx('button', { style: btn(false), disabled: busy, onClick: onCancel, children: 'Cancel' })
        : _jsx('button', { style: btn(false), disabled: busy, onClick: () => { setForm(EMPTY_CHANNEL); setSpCheck(null) }, children: 'Clear' }),
    ] }),
  ] })
}

const CHANNEL_COLS = ['ID', 'Name', 'Product', 'Mode', 'Model', 'Versions', 'Teams channel', 'SharePoint', 'Created', '']

// expires_at is stored as naive UTC ("2026-10-03T23:12:46"): show it in local time.
function localTime(utc) {
  if (!utc) return 'unknown'
  const d = new Date(String(utc).endsWith('Z') ? utc : `${utc}Z`)
  return isNaN(d) ? String(utc) : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

function ChannelsPage() {
  const [channels, setChannels] = useState(null)
  const [versions, setVersions] = useState([])
  const [packs, setPacks] = useState({ items: [], loading: true })
  const [models, setModels] = useState({ models: [], loading: true })
  const [editingId, setEditingId] = useState(null)
  const [processing, setProcessing] = useState(false)
  const [note, setNote] = useState({ text: '', kind: '' })
  const [teams, setTeams] = useState(null)
  const [signingIn, setSigningIn] = useState(false)
  const [polling, setPolling] = useState(false)

  const loadTeams = useCallback(async () => {
    const r = await api('/teams/status')
    setTeams(r.ok ? r.data : { signed_in: false, error: r.error })
  }, [])
  useEffect(() => { loadTeams(); const t = setInterval(loadTeams, 60000); return () => clearInterval(t) }, [loadTeams])

  // GET /models runs kiro-cli on a cold cache (up to ~20 s), so it never blocks the table.
  useEffect(() => {
    let live = true
    api('/models').then(r => {
      if (!live) return
      setModels({ models: listOf(r.data, 'models'), default_model: r.data && r.data.default_model, error: (r.data && r.data.error) || (r.ok ? '' : r.error), loading: false })
    })
    return () => { live = false }
  }, [])

  // POST /teams/signin may open a browser window for the Microsoft sign-in
  // and wait up to ~3 minutes for it. The token itself never reaches the page.
  async function signIn() {
    setSigningIn(true)
    setNote({ text: 'Signing in to Teams. Complete the Microsoft sign-in in the browser window if one opens…', kind: '' })
    const r = await api('/teams/signin', { method: 'POST', body: {} })
    setSigningIn(false)
    if (r.ok && r.data && r.data.ok) setNote({ text: `Signed in to Teams (${r.data.source || 'saved'}), valid until ${r.data.expires_at || 'unknown'} UTC.`, kind: 'ok' })
    else setNote({ text: `Teams sign-in failed: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
    loadTeams()
  }

  // POST /poll/now runs one poll cycle right away (no browser, no agent run).
  async function pollNow() {
    setPolling(true)
    setNote({ text: 'Polling Teams now…', kind: '' })
    const r = await api('/poll/now', { method: 'POST', body: {} })
    setPolling(false)
    if (r.ok && r.data && r.data.ok) setNote({ text: r.data.summary || 'Poll done.', kind: 'ok' })
    else setNote({ text: `Poll failed: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
    loadTeams()
  }

  // POST /process answers the oldest queued question now (it may take a while:
  // the answerer agent runs inside the request).
  async function processNext() {
    setProcessing(true)
    setNote({ text: 'Answering the oldest queued question…', kind: '' })
    const r = await api('/process', { method: 'POST', body: {} })
    setProcessing(false)
    if (!r.ok) { setNote({ text: `Could not process a question: ${r.error}`, kind: 'error' }); return }
    if (!r.data || !r.data.processed) { setNote({ text: 'No queued question to process.', kind: '' }); return }
    const res = r.data.result || {}
    const parts = [`Question #${res.question_id}: ${res.status || 'unknown status'}`]
    if (res.confidence != null) parts.push(`confidence ${Math.round(res.confidence * 100)}%`)
    if (res.needs_human) parts.push('needs human')
    if (res.posted) parts.push('posted to Teams')
    setNote({ text: parts.join(' · ') + (res.error ? ` (${res.error})` : ''), kind: res.error ? 'error' : 'ok' })
  }

  const load = useCallback(async () => {
    const [c, v, p] = await Promise.all([api('/channels'), api('/versions'), api('/packs')])
    if (c.ok) setChannels(listOf(c.data, 'channels'))
    else { setChannels([]); setNote({ text: `Could not load channels: ${c.error}`, kind: 'error' }) }
    if (v.ok) setVersions(listOf(v.data, 'versions'))
    setPacks({ items: p.ok ? listOf(p.data, 'packs') : [], loading: false })
  }, [])
  useEffect(() => { load() }, [load])

  const modelCell = (ch) => {
    if (!ch.model) return _jsx('span', { style: { color: C.muted }, children: 'Agent default' })
    const m = (models.models || []).find(x => x.id === ch.model)
    return m ? modelLabel(m) : ch.model
  }
  const versionsCell = (ch) => {
    const list = asList(ch.supported_versions).join(', ') || '—'
    return ch.default_version ? `${list} (default ${ch.default_version})` : list
  }
  const modeCell = (ch) => _jsxs('span', { children: [
    _jsx('span', { style: pill(MODE_COLOR[ch.mode] || C.muted), children: ch.mode || '—' }),
    ch.mode === 'auto' ? _jsx('span', { style: { ...hint, marginLeft: '6px' }, title: 'auto threshold', children: `≥ ${ch.auto_threshold ?? DEFAULT_THRESHOLD}` }) : null,
  ] })

  const rows = (channels || []).flatMap((ch, i) => {
    const key = ch.id ?? `row-${i}`
    const isEditing = editingId != null && editingId === ch.id
    const row = _jsxs('tr', { children: [
      _jsx('td', { style: { ...td, color: C.muted }, children: ch.id ?? '—' }),
      _jsx('td', { style: { ...td, fontWeight: 500, color: C.strong }, title: ch.disclosure ? `AI sentence: ${ch.disclosure}` : undefined, children: ch.name || '—' }),
      _jsx('td', { style: td, children: ch.product || '—' }),
      _jsx('td', { style: { ...td, whiteSpace: 'nowrap' }, children: modeCell(ch) }),
      _jsx('td', { style: td, children: modelCell(ch) }),
      _jsx('td', { style: td, children: versionsCell(ch) }),
      _jsx('td', { style: { ...td, ...mono }, title: `team ${ch.team_id || '—'}`, children: ch.thread_id || '—' }),
      _jsx('td', { style: td, children: ch.sharepoint_url && isHttpUrl(ch.sharepoint_url)
        ? _jsx('a', { href: ch.sharepoint_url, target: '_blank', rel: 'noreferrer noopener', style: { color: C.accent }, title: ch.sharepoint_url, children: 'folder' })
        : _jsx('span', { style: { color: C.muted }, children: 'none' }) }),
      _jsx('td', { style: { ...td, color: C.muted, whiteSpace: 'nowrap' }, children: shortTime(ch.created_at) }),
      _jsx('td', { style: { ...td, textAlign: 'right' }, children: ch.id != null && _jsx('button', { style: { ...btn(isEditing), padding: '3px 10px' }, 'aria-expanded': isEditing, onClick: () => setEditingId(isEditing ? null : ch.id), children: isEditing ? 'Close' : 'Edit' }) }),
    ] }, key)
    if (!isEditing) return [row]
    const editRow = _jsx('tr', { children: _jsx('td', { colSpan: CHANNEL_COLS.length, style: { ...td, background: tint(C.accent, 6) }, children: _jsxs('div', { style: { padding: '6px 4px' }, children: [
      _jsx('div', { style: sectionTitle, children: `Edit channel #${ch.id}${ch.name ? ` (${ch.name})` : ''}` }),
      _jsx(ChannelForm, { channel: ch, models, versions, packs, setNote, onDone: () => { setEditingId(null); load() }, onCancel: () => setEditingId(null) }),
    ] }) }) }, `edit-${key}`)
    return [row, editRow]
  })

  const table = _jsxs('div', { style: cardStyle, children: [
    _jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap', marginBottom: '8px' }, children: [
      _jsx('span', { style: { ...sectionTitle, marginBottom: 0 }, children: `Watched channels${channels ? ` (${channels.length})` : ''}` }),
      _jsx('span', { style: { flex: 1 } }),
      _jsx('span', { style: { ...hint, margin: 0, ...(teams && (teams.expired || !teams.signed_in) ? { color: C.danger, fontWeight: 700 } : {}) },
        title: teams && teams.last_renewal_failure && teams.last_renewal_failure.error ? `Last renewal failure: ${teams.last_renewal_failure.error}: ${teams.last_renewal_failure.description || ''}` : '',
        children: teams === null ? 'Teams: checking…'
          : !teams.signed_in ? 'Teams: not signed in'
          : teams.expired ? `Teams: sign-in EXPIRED at ${localTime(teams.expires_at)}, click Sign in to Teams`
          : `Teams: signed in until ${localTime(teams.expires_at)}` }),
      _jsx('button', { style: btn(false), disabled: signingIn, onClick: signIn, title: 'get a Teams token now; a browser window may open for the Microsoft sign-in', children: signingIn ? 'Signing in…' : 'Sign in to Teams' }),
      _jsx('button', { style: btn(false), disabled: polling, onClick: pollNow, title: 'read new Teams messages now instead of waiting for the next scheduled poll', children: polling ? 'Polling…' : 'Poll now' }),
      _jsx('button', { style: btn(false), disabled: processing, onClick: processNext, title: 'answer the oldest queued question now, without waiting for the answer loop', children: processing ? 'Processing…' : 'Process next question' }),
    ] }),
    channels === null
      ? _jsx('div', { style: hint, children: 'Loading…' })
      : channels.length === 0
        ? _jsx('div', { style: hint, children: 'No channel yet. Add the first Teams channel below.' })
        : _jsx('div', { style: { overflowX: 'auto' }, children: _jsxs('table', { style: { width: '100%', borderCollapse: 'collapse', fontSize: '12px', color: C.text }, children: [
            _jsx('thead', { children: _jsx('tr', { children: CHANNEL_COLS.map((h, i) => _jsx('th', { style: th, children: h }, h || `col-${i}`)) }) }),
            _jsx('tbody', { children: rows }),
          ] }) }),
  ] })

  const addForm = _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: 'Add a channel' }),
    _jsx(ChannelForm, { channel: null, models, versions, packs, setNote, onDone: load, onCancel: () => {} }),
  ] })

  return _jsxs('div', { children: [_jsx(Notice, { ...note }), table, addForm] })
}

// ═══════════════════════════ Review ═══════════════════════════
// A question back in the answer loop that still has an earlier draft is being
// redrafted: keep it on the Review page instead of letting it vanish.
const IN_PROGRESS = ['queued', 'classified', 'retrieved']
const isRedrafting = q => IN_PROGRESS.includes(String(q.status || '')) && !!draftOf(q).answer

// Shown names: 'rejected' is a CLOSED question; 'escalated' is open and waits for a person.
const STATUS_LABEL = { rejected: 'closed', escalated: 'needs an answer' }

const REVIEW_FILTERS = {
  pending: { label: 'Needs review', statuses: ['drafted', 'review', 'unparsed', 'escalated', ...IN_PROGRESS], keep: q => !IN_PROGRESS.includes(String(q.status || '')) || isRedrafting(q) },
  queued: { label: 'Queued (no draft yet)', statuses: ['queued', 'classified', 'retrieved'] },
  unposted: { label: 'Approved, not posted', statuses: ['approved'], keep: q => !q.posted_message_id && ['review', 'auto'].includes(String(q.channel_mode || '')) },
  all: { label: 'All open', statuses: ['queued', 'classified', 'retrieved', 'drafted', 'review', 'unparsed', 'escalated'] },
  closed: { label: 'Closed', statuses: ['rejected'] },
}

// A question row carries its latest draft nested (q.draft); older rows may be flat.
function draftOf(q) {
  const d = (q && q.draft && typeof q.draft === 'object') ? q.draft : (q || {})
  const answer = d.answer_text ?? d.answer ?? q.answer_text ?? ''
  let cites = d.citations ?? q.citations ?? []
  if (typeof cites === 'string') { try { const p = JSON.parse(cites); cites = Array.isArray(p) ? p : [cites] } catch { cites = cites ? [cites] : [] } }
  const confidence = d.confidence ?? q.latest_draft_confidence ?? q.confidence
  return {
    answer: String(answer || ''),
    citations: Array.isArray(cites) ? cites.filter(c => c != null && c !== '') : [],
    confidence: typeof confidence === 'number' ? confidence : null,
    needsHuman: !!(d.needs_human ?? q.needs_human),
    version: d.version ?? q.version ?? '',
    links: Array.isArray(d.links) ? d.links.filter(l => l && isHttpUrl(l.url)) : [],
    verification: (() => { let v = d.verification ?? q.draft_verification; if (typeof v === 'string') { try { v = JSON.parse(v) } catch { v = null } } return v && typeof v === 'object' ? v : null })(),
  }
}

// A citation is a string (id, path or URL) or an object {title, source, uri, ...}.
function Citation({ c }) {
  const mono = { fontFamily: 'var(--mono)' }
  if (c && typeof c === 'object') {
    const href = c.uri || c.url || ''
    const label = c.title || c.id || href || c.source || JSON.stringify(c)
    return _jsxs('span', { children: [
      c.source && _jsx('span', { style: { ...pill(C.info), marginRight: '6px' }, children: c.source }),
      isHttpUrl(href)
        ? _jsx('a', { href, target: '_blank', rel: 'noreferrer noopener', style: { color: C.accent }, children: label })
        : _jsx('span', { style: mono, title: href || undefined, children: label }),
    ] })
  }
  const s = String(c)
  return isHttpUrl(s)
    ? _jsx('a', { href: s, target: '_blank', rel: 'noreferrer noopener', style: { color: C.accent }, children: s })
    : _jsx('span', { style: mono, children: s })
}

// What the approve call did, in one line for the notice.
function approveMessage(id, data, edited) {
  const d = data || {}
  const parts = [`Question #${id} ${d.resumed ? 'approval resumed' : edited ? 'approved with edits' : 'approved'}`]
  if (d.posting === 'posted') parts.push('posted to Teams')
  else if (d.posting === 'failed') parts.push(`posting to Teams FAILED${d.posting_error ? `: ${d.posting_error}` : ''}; retry it from "Approved, not posted"`)
  else if (d.posting === 'already_posted') parts.push('already posted')
  else if (d.posting === 'in_progress') parts.push('a post is already in progress')
  else if (d.posting === 'shadow') parts.push('not posted (shadow mode)')
  const uploads = Array.isArray(d.uploads) ? d.uploads : []
  const failedUploads = uploads.filter(u => !u.ok)
  if (uploads.length) {
    parts.push(failedUploads.length
      ? `${uploads.length - failedUploads.length} of ${uploads.length} files uploaded to SharePoint (failed: ${failedUploads.map(u => u.name || '?').join(', ')})`
      : `${uploads.length} file${uploads.length > 1 ? 's' : ''} uploaded to SharePoint`)
  }
  if (d.knowledge_write === 'failed') parts.push('saving it to knowledge failed; approve again to retry')
  return { text: parts.join(' · ') + '.', kind: (d.posting === 'failed' || d.knowledge_write === 'failed' || failedUploads.length) ? 'error' : 'ok' }
}

// ── Dictate (dashboard STT) + Improve wording (app copy editor) ──
const MIC_DEVICE_KEY = 'mc-mic-device-id'
function pickMimeType() {
  if (typeof MediaRecorder === 'undefined') return ''
  for (const mt of ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg']) if (MediaRecorder.isTypeSupported(mt)) return mt
  return ''
}
async function acquireMic() {
  let id = ''
  try { id = localStorage.getItem(MIC_DEVICE_KEY) || '' } catch {}
  if (!id) return navigator.mediaDevices.getUserMedia({ audio: true })
  try { return await navigator.mediaDevices.getUserMedia({ audio: { deviceId: { exact: id } } }) }
  catch { return navigator.mediaDevices.getUserMedia({ audio: true }) }
}
function micErrorText(e) {
  const n = e && e.name
  if (n === 'NotAllowedError' || n === 'SecurityError') return 'Microphone access was refused.'
  if (n === 'NotFoundError' || n === 'OverconstrainedError') return 'No microphone found.'
  if (n === 'NotReadableError') return 'The microphone is busy in another app.'
  return 'Could not start the microphone.'
}

// Voice-enabled field: Dictate appends text; Improve wording replaces it without submitting.
function AnswerEditor({ id, value, onChange, onNote, compact = false, label = 'Edit the draft answer', placeholder = '', showImprove = true }) {
  const [dictation, setDictation] = useState('idle')   // idle | starting | recording | transcribing
  const [improving, setImproving] = useState(false)
  const recRef = useRef(null)
  const chunksRef = useRef([])
  const discardRef = useRef(false)
  const valueRef = useRef(value)
  valueRef.current = value
  useEffect(() => () => {
    const mr = recRef.current
    if (mr) { discardRef.current = true; mr.stream.getTracks().forEach(t => t.stop()); if (mr.state === 'recording') mr.stop() }
  }, [])

  async function startDictation() {
    if (dictation !== 'idle' || improving) return
    onNote('')
    if (typeof MediaRecorder === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      onNote('Dictation is not supported in this browser. You can still type or use system dictation.'); return
    }
    setDictation('starting')
    window.dispatchEvent(new CustomEvent('voice-stop'))
    let stream
    try { stream = await acquireMic() } catch (e) { onNote(micErrorText(e)); setDictation('idle'); return }
    let mimeType, mr
    try {
      mimeType = pickMimeType()
      mr = new MediaRecorder(stream, mimeType ? { mimeType } : undefined)
    } catch {
      stream.getTracks().forEach(t => t.stop()); setDictation('idle')
      onNote('Could not start recording. You can still type or use system dictation.'); return
    }
    chunksRef.current = []; discardRef.current = false
    mr.ondataavailable = e => { if (e.data.size) chunksRef.current.push(e.data) }
    mr.onstop = async () => {
      stream.getTracks().forEach(t => t.stop()); recRef.current = null
      if (discardRef.current) { discardRef.current = false; chunksRef.current = []; setDictation('idle'); return }
      const blob = new Blob(chunksRef.current, { type: mimeType || 'audio/webm' }); chunksRef.current = []
      if (blob.size < 100) { setDictation('idle'); return }
      setDictation('transcribing')
      const ext = mimeType.includes('mp4') ? 'mp4' : mimeType.includes('ogg') ? 'ogg' : 'webm'
      const fd = new FormData(); fd.append('audio', blob, 'recording.' + ext)
      try {
        const r = await fetch('/api/stt/transcribe', { method: 'POST', body: fd })
        const j = await r.json().catch(() => ({}))
        if (!r.ok || j.error) onNote(r.status === 503 ? 'Voice input is not available: check Settings → Voice (speech to text).' : 'Transcription failed: ' + (j.error || 'HTTP ' + r.status))
        else if (j.text && j.text.trim()) { const cur = valueRef.current || ''; onChange(cur.trim() ? cur.replace(/\s+$/, '') + '\n\n' + j.text.trim() : j.text.trim()) }
        else onNote('Nothing was heard.')
      } catch { onNote('Transcription request failed. Your text is untouched.') }
      finally { setDictation('idle') }
    }
    try { mr.start(); recRef.current = mr; setDictation('recording') }
    catch {
      stream.getTracks().forEach(t => t.stop()); setDictation('idle')
      onNote('Could not start recording. You can still type or use system dictation.')
    }
  }
  function stopDictation(discard) {
    const mr = recRef.current
    if (!mr || mr.state !== 'recording') return
    discardRef.current = !!discard; mr.stop()
  }
  async function improve() {
    const original = valueRef.current || ''
    const p = original.trim()
    if (!p || improving || dictation !== 'idle') return
    setImproving(true); onNote('')
    try {
      const r = await fetch(`${API}/wording`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: original }) })
      if (!r.ok) { onNote('Improve unavailable (HTTP ' + r.status + '). Your text is untouched.'); return }
      const j = await r.json()
      if (j?.error || j?.ok === false) { onNote('Improve wording failed. Your text is untouched.'); return }
      if (valueRef.current !== original) { onNote('Text changed while improving. Your latest edits are kept.'); return }
      if (j && j.changed && typeof j.text === 'string' && j.text.trim()) { onChange(j.text); onNote('Wording improved.') }
      else onNote('Left as it is: the model saw nothing worth changing.')
    } catch { onNote('Improve failed. Your text is untouched.') }
    finally { setImproving(false) }
  }
  const lineCount = String(value || '').split('\n').length + 2
  const rows = compact ? Math.min(12, Math.max(3, lineCount)) : Math.min(40, Math.max(14, lineCount))
  const pillBtn = (active) => ({ background: active ? C.danger : 'transparent', color: active ? '#fff' : C.text, border: `1px solid ${active ? C.danger : C.border}`, padding: '4px 12px', borderRadius: '9999px', fontSize: '12px', cursor: 'pointer', whiteSpace: 'nowrap' })
  return _jsxs('div', { children: [
    _jsx('textarea', { id, 'aria-label': label, placeholder, rows, style: { ...inputStyle, width: '100%', minHeight: compact ? '70px' : '320px', fontSize: '13px', lineHeight: 1.5, padding: '10px', resize: 'vertical', fontFamily: 'inherit' },
      value, onChange: e => onChange(e.target.value),
      onKeyDown: e => { if (e.key === 'Escape' && dictation === 'recording') { e.preventDefault(); stopDictation(true); onNote('Dictation discarded.') } } }),
    _jsxs('div', { style: { display: 'flex', gap: '8px', alignItems: 'center', marginTop: '6px', flexWrap: 'wrap' }, children: [
      _jsx('button', { type: 'button', style: pillBtn(dictation === 'recording'), disabled: dictation === 'transcribing' || dictation === 'starting' || improving, 'aria-pressed': dictation === 'recording',
        onClick: () => dictation === 'recording' ? stopDictation(false) : startDictation(),
        title: dictation === 'recording' ? 'Stop and add the speech as text (Esc discards it)' : 'Dictate: your speech is added at the end of the text',
        children: dictation === 'recording' ? 'Stop dictation' : dictation === 'idle' ? 'Dictate' : dictation === 'starting' ? 'Starting dictation…' : 'Transcribing…' }),
      showImprove && _jsx('button', { type: 'button', style: pillBtn(false), disabled: improving || !String(value || '').trim() || dictation !== 'idle', onClick: improve,
        title: 'Improve wording in this field, keeping facts and references unchanged', children: improving ? 'Improving wording…' : 'Improve wording' }),
      dictation === 'recording' ? _jsx('span', { style: { fontSize: '11px', color: C.danger }, children: 'Recording. Click Stop dictation when done, Esc to discard.' }) : null,
    ] }),
  ] })
}

// Same Markdown subset, same rules as backend/teams_post.markdown_to_html: the
// draft is shown the way it will look in Teams. Escaped FIRST, so no tag from the
// text survives; only the tags built here are rendered.
function escHtml(t) { return String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#x27;') }
function mdInline(e) {
  return e.split(/(`[^`\n]+`)/).map(part => (part.length > 1 && part[0] === '`' && part.endsWith('`'))
    ? `<code>${part.slice(1, -1)}</code>`
    : part.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>').replace(/https:\/\/[^\s<()]+[^\s<().,;:!?]/g, u => `<a href="${u}" target="_blank" rel="noreferrer noopener">${u}</a>`)).join('')
}
function markdownToHtml(text) {
  const lines = escHtml(String(text || '').replace(/\r\n/g, '\n')).split('\n')
  const blocks = []; let para = []; let items = []; let kind = ''
  const flushPara = () => { if (para.length) { blocks.push('<p>' + para.map(mdInline).join('<br>') + '</p>'); para = [] } }
  const flushList = () => { if (items.length) { const tag = kind === 'ol' ? 'ol' : 'ul'; blocks.push(`<${tag}>` + items.map(x => `<li>${mdInline(x)}</li>`).join('') + `</${tag}>`); items = [] } kind = '' }
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (line.trim().startsWith('```')) {
      flushPara(); flushList(); const code = []
      for (i++; i < lines.length && !lines[i].trim().startsWith('```'); i++) code.push(lines[i])
      blocks.push('<pre><code>' + code.join('\n') + '</code></pre>'); continue
    }
    const ol = line.match(/^\s*(\d+)[.)]\s+(.*)$/), ul = line.match(/^\s*[-*\u2022]\s+(.*)$/)
    if (ol || ul) { flushPara(); const k = ol ? 'ol' : 'ul'; if (kind && kind !== k) flushList(); kind = k; items.push(ol ? ol[2] : ul[1]) }
    else if (!line.trim()) { flushPara(); flushList() }
    else if (items.length && /^(  |\t)/.test(line)) items[items.length - 1] += '<br>' + line.trim()
    else { flushList(); para.push(line.trim()) }
  }
  flushPara(); flushList()
  return blocks.join('')
}

const KEEP_EDITS = 'Redraft this answer applying the current HOUSE RULES and fixing anything the passages contradict. The previous draft was written or edited by a human support engineer: keep all of its content, facts and wording, and change only what a rule or a passage requires.'

// Every draft of a question, newest first; any one can be restored as the current draft.
function DraftHistory({ q, onNote, onDone }) {
  const [items, setItems] = useState(null)
  const [busy, setBusy] = useState(false)
  async function open(e) {
    if (!e.currentTarget.open || items) return
    const r = await api(`/questions/${encodeURIComponent(q.id)}/drafts`)
    setItems(r.ok ? listOf(r.data, 'drafts') : [])
  }
  async function restore(d) {
    setBusy(true)
    const r = await api(`/questions/${encodeURIComponent(q.id)}/drafts`, { method: 'POST', body: { answer_text: d.answer_text } })
    setBusy(false)
    if (r.ok && r.data && r.data.ok) { onNote({ text: `Draft from ${shortTime(d.created_at)} restored as the current draft of #${q.id}.`, kind: 'ok' }); setItems(null); onDone() }
    else onNote({ text: `Could not restore: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
  }
  return _jsxs('details', { style: { marginTop: '8px', fontSize: '12px' }, onToggle: open, children: [
    _jsx('summary', { style: { cursor: 'pointer', color: C.text }, children: '🕘 Draft history (every version is kept)' }),
    items === null ? _jsx('div', { style: hint, children: 'Loading…' })
      : _jsx('ul', { style: { margin: '4px 0 0', paddingLeft: '18px' }, children: items.map((d, i) => _jsxs('li', { style: { marginBottom: '6px', color: C.text }, children: [
          _jsx('b', { children: `${shortTime(d.created_at)} · ${d.origin}${typeof d.confidence === 'number' ? ` · ${Math.round(d.confidence * 100)}%` : ''}${i === 0 ? ' · current' : ''}` }), ' ',
          i > 0 && _jsx('button', { style: { ...btn(false), padding: '1px 8px', fontSize: '11px' }, disabled: busy, onClick: () => restore(d), children: 'Restore' }),
          _jsx('div', { style: { color: C.muted, whiteSpace: 'pre-wrap' }, children: String(d.answer_text || '').slice(0, 300) + (String(d.answer_text || '').length > 300 ? '…' : '') }),
        ] }, d.id)) }),
  ] })
}

// "Amend": the reviewer says (or dictates) what to change; the answer agent
// rewrites the draft with it, using the same knowledge, rules and local check.
// The result is a NEW draft; nothing is posted until the reviewer approves.
const SIMPLER_ENGLISH = 'Improve the wording only: clear, simple English and short sentences for non-native readers. Keep every fact, step, command and setting exactly as it is. Do not add or remove information.'
function AmendPanel({ q, baseText, onDone, onNote }) {
  const [instruction, setInstruction] = useState('')
  const [busy, setBusy] = useState(false)
  const [keep, setKeep] = useState(false)
  async function apply(text) {
    const ins = (text ?? instruction).trim()
    if (!ins || busy) return
    setBusy(true)
    onNote({ text: `Rewriting the answer to #${q.id} with your changes. This takes about a minute…`, kind: '' })
    if (baseText && baseText !== draftOf(q).answer) {
      // The reviewer edited the draft before asking for changes: keep that version in the history first.
      const sv = await api(`/questions/${encodeURIComponent(q.id)}/drafts`, { method: 'POST', body: { answer_text: baseText } })
      if (!(sv.ok && sv.data && sv.data.ok)) { setBusy(false); onNote({ text: `Could not save your edits before amending: ${(sv.data && sv.data.error) || sv.error}`, kind: 'error' }); return }
    }
    const r = await api(`/questions/${encodeURIComponent(q.id)}/amend`, { method: 'POST', body: { answer: baseText || '', instruction: ins } })
    setBusy(false)
    if (r.ok && r.data && r.data.ok) {
      const c = typeof r.data.confidence === 'number' ? ` Confidence ${Math.round(r.data.confidence * 100)}%.` : ''
      let kept = ''
      if (keep && text == null && q.product) {
        const g = await api('/guidance', { method: 'POST', body: { product: q.product, kind: 'note', text: ins.slice(0, 500), source_question_id: q.id } })
        kept = g.ok && g.data && g.data.ok ? ' Also saved as a lesson for future answers.' : ' (Saving it as a lesson failed.)'
        window.dispatchEvent(new CustomEvent('vse-guidance-changed'))
      }
      onNote({ text: `New draft for #${q.id} written with your changes.${c}${kept} Read it, then approve.`, kind: 'ok' })
      setInstruction('')
      onDone()
    } else onNote({ text: `Could not amend #${q.id}: ${(r.data && r.data.error) || r.error}. Your instructions are kept.`, kind: 'error' })
  }
  return _jsxs('div', { style: { marginTop: '10px', padding: '8px 10px', border: `2px solid ${C.accent}`, borderRadius: '6px', background: tint(C.accent, 8), color: C.text }, children: [
    _jsx('div', { style: { fontSize: '13px', fontWeight: 700, color: C.text, marginBottom: '4px' }, children: '✏️ Instructions to the engineer (not sent to the asker)' }),
    _jsx('div', { style: { ...hint, marginBottom: '6px' }, children: 'Type or dictate what is missing or wrong, and any extra information. The engineer rewrites the answer with it. Your facts are used as they are. Nothing is posted until you approve.' }),
    _jsx(AnswerEditor, { id: `vse-amend-${q.id}`, value: instruction, onChange: setInstruction, compact: true, label: 'What to change in the answer',
      placeholder: 'e.g. Also explain that the job must be enabled first, and add the link to the Schedule page.', onNote: t => onNote({ text: t, kind: '' }) }),
    _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '6px', flexWrap: 'wrap' }, children: [
      _jsx('button', { style: btn(true), disabled: busy || !instruction.trim(), onClick: () => apply(), children: busy ? 'Rewriting…' : 'Apply changes' }),
      _jsx('button', { style: btn(false), disabled: busy, onClick: () => apply(SIMPLER_ENGLISH), title: 'Rewrite the wording only, keeping every fact', children: 'Simpler English' }),
      _jsxs('label', { style: { fontSize: '12px', color: C.text, display: 'flex', alignItems: 'center', gap: '4px' }, children: [
        _jsx('input', { type: 'checkbox', checked: keep, onChange: e => setKeep(e.target.checked) }),
        'Also keep this as a lesson for future answers',
      ] }),
    ] }),
  ] })
}

// "We have seen your question": a short reply in the thread while the question waits.
const DEFAULT_ACK = 'Thanks, we have seen your question. A support engineer is looking into it and will reply in this thread.'
function AckRow({ q, onNote, onDone }) {
  const [open, setOpen] = useState(false)
  const [text, setText] = useState(DEFAULT_ACK)
  const [busy, setBusy] = useState(false)
  if (q.acknowledged_at) return null
  if (!['review', 'auto'].includes(String(q.channel_mode || ''))) return null
  async function send() {
    setBusy(true)
    const r = await api(`/questions/${encodeURIComponent(q.id)}/acknowledge`, { method: 'POST', body: { text } })
    setBusy(false)
    if (r.ok && r.data && r.data.ok) { onNote({ text: `Told the asker of #${q.id} that the question is seen. It stays in the queue until you answer it.`, kind: 'ok' }); setOpen(false); onDone() }
    else onNote({ text: `Could not acknowledge #${q.id}: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
  }
  if (!open) return _jsx('button', { style: btn(false), onClick: () => setOpen(true), title: 'post a short "we have seen your question" reply in the thread; the question stays in the queue', children: '👋 Acknowledge in Teams' })
  return _jsxs('div', { style: { flexBasis: '100%', marginTop: '6px', padding: '8px 10px', border: `1px dashed ${C.border}`, borderRadius: '6px' }, children: [
    _jsx('div', { style: { ...hint, marginBottom: '4px' }, children: 'Posted now in the question thread, under your name, without the AI sentence. The question stays in the queue.' }),
    _jsx('textarea', { 'aria-label': 'Acknowledgement text', rows: 2, style: { ...inputStyle, width: '100%', fontFamily: 'inherit' }, value: text, onChange: e => setText(e.target.value) }),
    _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '6px' }, children: [
      _jsx('button', { style: btn(true), disabled: busy || !text.trim(), onClick: send, children: busy ? 'Posting…' : 'Post acknowledgement' }),
      _jsx('button', { style: btn(false), disabled: busy, onClick: () => setOpen(false), children: 'Cancel' }),
    ] }),
  ] })
}

// "Teach the engineer": subjects it must not bring up unless the question is about them.
function TeachRow({ product, questionId, onSaved, onNote }) {
  const [subject, setSubject] = useState('')
  const [why, setWhy] = useState('')
  const [busy, setBusy] = useState(false)
  async function save() {
    const s = subject.trim()
    if (!s || !product) return
    setBusy(true)
    const r = await api('/guidance', { method: 'POST', body: { product, kind: 'avoid', subject: s, text: why.trim(), source_question_id: questionId } })
    setBusy(false)
    if (r.ok && r.data && r.data.ok) { onNote(r.data.duplicate ? `Already a rule: do not mention ${s}.` : `Rule saved for ${product}: do not mention ${s} unless the question is about it. Redraft to apply it here.`); setSubject(''); setWhy(''); onSaved() }
    else onNote(`Could not save the rule: ${(r.data && r.data.error) || r.error}`)
  }
  return _jsxs('div', { style: { marginTop: '10px', padding: '8px 10px', border: `1px dashed ${C.border}`, borderRadius: '6px' }, children: [
    _jsx('div', { style: { ...hint, marginBottom: '4px' }, children: `Teach the engineer (${product || 'no product'}): never mention this unless the question is directly about it` }),
    _jsxs('div', { style: { display: 'flex', gap: '6px', flexWrap: 'wrap' }, children: [
      _jsx('input', { 'aria-label': 'Subject to avoid', style: { ...inputStyle, flex: '1 1 160px' }, placeholder: 'Subject, e.g. Slack', value: subject, onChange: e => setSubject(e.target.value) }),
      _jsx('input', { 'aria-label': 'Reason (optional)', style: { ...inputStyle, flex: '2 1 240px' }, placeholder: 'Why (optional), e.g. organization does not use Slack', value: why, onChange: e => setWhy(e.target.value) }),
      _jsx('button', { style: btn(false), disabled: busy || !subject.trim() || !product, onClick: save, children: busy ? 'Saving…' : 'Add rule' }),
    ] }),
  ] })
}

// Active rules for the products on screen, each removable.
function GuidanceSection() {
  const [rules, setRules] = useState(null)
  const [note, setNote] = useState({ text: '', kind: '' })
  const [products, setProducts] = useState([])
  const [product, setProduct] = useState('')
  const [kind, setKind] = useState('note')
  const [subject, setSubject] = useState('')
  const [text, setText] = useState('')
  const [saving, setSaving] = useState(false)
  useEffect(() => { api('/channels').then(r => {
    const ps = [...new Set(listOf(r.data, 'channels').map(c => c.product).filter(Boolean))]
    setProducts(ps); setProduct(p => p || ps[0] || '')
  }) }, [])
  async function addLesson() {
    if (!product || saving) return
    setSaving(true)
    const body = kind === 'avoid' ? { product, kind, subject: subject.trim(), text: text.trim() } : { product, kind, text: text.trim() }
    const r = await api('/guidance', { method: 'POST', body })
    setSaving(false)
    if (r.ok && r.data && r.data.ok) { setNote({ text: r.data.duplicate ? 'That lesson already exists.' : 'Lesson saved. Every new draft, redraft and amendment follows it.', kind: 'ok' }); setSubject(''); setText(''); load() }
    else setNote({ text: `Could not save the lesson: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
  }
  const canSave = product && (kind === 'avoid' ? subject.trim() : text.trim())
  const load = useCallback(async () => {
    const r = await api('/guidance')
    setRules(r.ok ? listOf(r.data, 'guidance') : [])
  }, [])
  useEffect(() => { load() }, [load])
  useEffect(() => { const f = () => load(); window.addEventListener('vse-guidance-changed', f); return () => window.removeEventListener('vse-guidance-changed', f) }, [load])
  async function remove(g) {
    const r = await api(`/guidance/${encodeURIComponent(g.id)}/remove`, { method: 'POST', body: {} })
    if (r.ok) { setNote({ text: `Rule removed: ${g.subject || g.text}.`, kind: 'ok' }); load() }
    else setNote({ text: `Could not remove the rule: ${r.error}`, kind: 'error' })
  }
  return _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: `What the engineer has been taught${rules ? ` (${rules.length})` : ''}` }),
    _jsx(Notice, { ...note }),
    rules === null ? _jsx('div', { style: hint, children: 'Loading…' })
      : rules.length === 0 ? _jsx('div', { style: hint, children: 'No lesson yet.' })
      : _jsx('ul', { style: { margin: 0, paddingLeft: '18px', fontSize: '12px', color: C.text }, children: rules.map(g => _jsxs('li', { style: { marginBottom: '4px' }, children: [
          _jsx('span', { style: pill(C.info), children: g.product }), ' ',
          g.kind === 'avoid' ? `Do not mention ${g.subject} unless the question is about it.` : g.text,
          g.kind === 'avoid' && g.text ? _jsx('span', { style: { color: C.muted }, children: ` (${g.text})` }) : null, ' ',
          _jsx('button', { style: { ...btn(false, C.danger), padding: '1px 8px', fontSize: '11px' }, onClick: () => remove(g), children: 'Remove' }),
        ] }, g.id)) }),
    _jsxs('div', { style: { marginTop: '10px', padding: '8px 10px', border: `1px dashed ${C.border}`, borderRadius: '6px' }, children: [
      _jsx('div', { style: { fontSize: '13px', fontWeight: 700, color: C.text, marginBottom: '6px' }, children: '➕ Add a lesson' }),
      _jsxs('div', { style: { display: 'flex', gap: '6px', flexWrap: 'wrap', alignItems: 'center' }, children: [
        _jsx('select', { 'aria-label': 'Product', style: inputStyle, value: product, onChange: e => setProduct(e.target.value),
          children: (products.length ? products : ['']).map(p => _jsx('option', { value: p, children: p || 'no product' }, p)) }),
        _jsxs('select', { 'aria-label': 'Kind of lesson', style: inputStyle, value: kind, onChange: e => setKind(e.target.value), children: [
          _jsx('option', { value: 'note', children: 'Rule to follow' }),
          _jsx('option', { value: 'avoid', children: 'Subject to avoid' }),
        ] }),
        kind === 'avoid' && _jsx('input', { 'aria-label': 'Subject to avoid', style: { ...inputStyle, flex: '1 1 140px' }, placeholder: 'Subject, e.g. Slack', value: subject, onChange: e => setSubject(e.target.value) }),
      ] }),
      _jsx('textarea', { 'aria-label': kind === 'avoid' ? 'Reason (optional)' : 'The rule', rows: 2, maxLength: 500,
        style: { ...inputStyle, width: '100%', marginTop: '6px', fontFamily: 'inherit' },
        placeholder: kind === 'avoid' ? 'Why (optional), e.g. organization does not use Slack' : 'e.g. When a question is about installing, always say that Kiro Crew needs a Kiro plan and kiro-cli first.',
        value: text, onChange: e => setText(e.target.value) }),
      _jsx('button', { style: { ...btn(true), marginTop: '6px' }, disabled: !canSave || saving, onClick: addLesson, children: saving ? 'Saving…' : 'Save lesson' }),
    ] }),
  ] })
}

// Screenshots attached to a question, plus what the vision step read from them.
function Screenshots({ q }) {
  const images = Array.isArray(q.images) ? q.images : []
  if (!images.length) return null
  const v = q.image_context && typeof q.image_context === 'object' ? q.image_context : null
  return _jsxs('div', { style: { marginBottom: '10px' }, children: [
    _jsx('div', { style: { ...hint, marginBottom: '4px' }, children: `Screenshots (${images.length})` }),
    _jsx('div', { style: { display: 'flex', gap: '8px', flexWrap: 'wrap' }, children: images.map((img, i) => {
      const src = `${API}/questions/${encodeURIComponent(q.id)}/images/${i + 1}`
      return _jsx('a', { href: src, target: '_blank', rel: 'noopener noreferrer', title: `${img.name || 'screenshot'} (open full size)`,
        children: _jsx('img', { src, alt: `Screenshot ${i + 1} attached to question ${q.id}`, style: { maxHeight: '160px', maxWidth: '280px', border: `1px solid ${C.border}`, borderRadius: '4px', display: 'block' } }) }, i)
    }) }),
    v ? _jsxs('div', { style: { fontSize: '12px', color: C.text, marginTop: '6px', background: C.bg, border: `1px solid ${C.border}`, borderRadius: '6px', padding: '8px' }, children: [
        _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: v.relevant === false ? 'What the engineer read (looks unrelated to the question)' : 'What the engineer read in the screenshots' }),
        v.summary ? _jsx('div', { children: v.summary }) : null,
        v.screen ? _jsx('div', { style: { color: C.muted }, children: `Screen: ${v.screen}` }) : null,
        (v.errors || []).length ? _jsx('div', { style: { color: C.danger }, children: `Errors: ${v.errors.join(' · ')}` }) : null,
        (v.search_terms || []).length ? _jsx('div', { style: { color: C.muted }, children: `Searched for: ${v.search_terms.join(', ')}` }) : null,
      ] })
      : _jsx('div', { style: { ...hint, marginTop: '4px', fontStyle: 'italic' }, children: 'Not read yet: the engineer reads screenshots when it answers.' }),
  ] })
}

// Large confidence badge: number, word and a bar, coloured green / amber / red.
function ConfidenceBadge({ value }) {
  const pct = Math.max(0, Math.min(100, Math.round(Number(value) * 100)))
  const color = pct >= 80 ? C.ok : pct >= 50 ? C.warn : C.danger
  const word = pct >= 80 ? 'high' : pct >= 50 ? 'medium' : 'low'
  return _jsxs('span', { role: 'img', 'aria-label': `confidence ${pct}% (${word})`, title: 'The answer agent\'s own confidence in this draft',
    style: { display: 'inline-flex', alignItems: 'center', gap: '8px', border: `2px solid ${color}`, borderRadius: '9999px', padding: '3px 12px 3px 10px', background: C.bg }, children: [
      _jsx('span', { style: { fontSize: '16px', fontWeight: 800, color }, children: `${pct}%` }),
      _jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: C.text, textTransform: 'uppercase', letterSpacing: '0.04em' }, children: `${word} confidence` }),
      _jsx('span', { 'aria-hidden': true, style: { width: '64px', height: '6px', borderRadius: '3px', background: C.border, overflow: 'hidden', display: 'inline-block' },
        children: _jsx('span', { style: { display: 'block', width: `${pct}%`, height: '100%', background: color } }) }),
    ] })
}

// Independent check by the local model: grounding, on-topic, search match.
function VerificationPanel({ v }) {
  if (!v) return _jsx('div', { style: { ...hint, marginTop: '8px', fontStyle: 'italic' }, children: 'Not checked by the local model (drafted before the check existed, or the check is turned off).' })
  const s = v.search || {}
  const color = v.flag === 'ok' ? C.ok : v.flag === 'check' ? C.danger : C.muted
  const title = v.flag === 'ok' ? '✓ Local check passed' : v.flag === 'check' ? '⚠ Check carefully' : 'Local check did not run'
  const counts = (v.claims || []).reduce((a, c) => { a[c.verdict] = (a[c.verdict] || 0) + 1; return a }, {})
  const vColor = { supported: C.ok, partly: C.warn, unsupported: C.danger }
  return _jsxs('div', { style: { marginTop: '10px', border: `2px solid ${color}`, borderRadius: '6px', padding: '8px 10px', background: C.bg }, children: [
    _jsxs('div', { style: { display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }, children: [
      _jsx('span', { style: { fontSize: '14px', fontWeight: 800, color }, children: title }),
      v.ok ? _jsx('span', { style: { fontSize: '13px', fontWeight: 600, color: C.text }, children: `Grounded ${Math.round((v.grounded || 0) * 100)}%` }) : null,
      v.ok ? _jsx('span', { style: { fontSize: '13px', fontWeight: 600, color: v.on_topic ? C.ok : C.danger }, children: v.on_topic ? 'On topic' : 'Off topic: not in the docs' }) : null,
      _jsx('span', { style: { fontSize: '12px', color: s.weak ? C.danger : C.muted }, children: `Search: top ${typeof s.top_score === 'number' ? s.top_score.toFixed(3) : '—'} · ${s.kb_citations_found ?? 0}/${s.kb_citations ?? 0} citations found${s.weak ? ' · weak match' : ''}` }),
      _jsx('span', { style: { ...hint }, children: `${v.model || ''}${v.ms ? ` · ${Math.round(v.ms / 1000)} s` : ''}` }),
    ] }),
    v.ok && v.on_topic_reason ? _jsx('div', { style: { fontSize: '12px', color: C.text, marginTop: '4px' }, children: v.on_topic_reason }) : null,
    !v.ok && v.error ? _jsx('div', { style: { ...hint, marginTop: '4px' }, children: v.error }) : null,
    (v.claims || []).length ? _jsxs('details', { style: { marginTop: '6px' }, children: [
      _jsx('summary', { style: { fontSize: '12px', cursor: 'pointer', color: C.text }, children: `Claims: ${counts.supported || 0} supported · ${counts.partly || 0} partly · ${counts.unsupported || 0} unsupported` }),
      _jsx('ul', { style: { margin: '4px 0 0', paddingLeft: '18px', fontSize: '12px' }, children: v.claims.map((c, i) => _jsxs('li', { style: { marginBottom: '2px', color: C.text }, children: [
        _jsx('span', { style: { color: vColor[c.verdict] || C.muted, fontWeight: 700 }, children: c.verdict }), ' ', c.claim, c.passage ? _jsx('span', { style: { color: C.muted }, children: ` (passage ${c.passage})` }) : null,
      ] }, i)) }),
    ] }) : null,
  ] })
}

function ReviewPage() {
  const [questions, setQuestions] = useState(null)
  const [filter, setFilter] = useState('pending')
  const [edits, setEdits] = useState({})     // question id -> edited answer text
  const [editing, setEditing] = useState({})  // question id -> bool
  const [busyId, setBusyId] = useState(null)
  const [note, setNote] = useState({ text: '', kind: '' })

  const load = useCallback(async () => {
    const r = await api('/questions')
    if (r.ok) setQuestions(listOf(r.data, 'questions'))
    else { setQuestions([]); setNote({ text: `Could not load questions: ${r.error}`, kind: 'error' }) }
  }, [])
  useEffect(() => { load() }, [load])

  const current = REVIEW_FILTERS[filter]
  const shown = (questions || []).filter(q => current.statuses.includes(String(q.status || '')) && (!current.keep || current.keep(q)))
    .sort((a, b) => String(a.received_at || '').localeCompare(String(b.received_at || '')))   // oldest first: first asked, first answered

  // While a question is being (re)drafted, refresh every 10 s so the new draft appears on its own.
  const anyInProgress = (questions || []).some(q => IN_PROGRESS.includes(String(q.status || '')))
  useEffect(() => {
    if (!anyInProgress) return undefined
    const t = setInterval(load, 10000)
    return () => clearInterval(t)
  }, [anyInProgress, load])

  const hasUnsaved = q => !!editing[q.id] && edits[q.id] != null && edits[q.id].trim() !== '' && edits[q.id] !== draftOf(q).answer

  // Keep the reviewer's text as the newest draft (server side), so nothing typed is lost.
  async function saveEdits(q, quiet) {
    const r = await api(`/questions/${encodeURIComponent(q.id)}/drafts`, { method: 'POST', body: { answer_text: edits[q.id] } })
    if (!(r.ok && r.data && r.data.ok)) { setNote({ text: `Could not save your edits to #${q.id}: ${(r.data && r.data.error) || r.error}. Your text is still in the editor.`, kind: 'error' }); return false }
    setEdits(e => { const n = { ...e }; delete n[q.id]; return n })
    setEditing(e => ({ ...e, [q.id]: false }))
    if (!quiet) { setNote({ text: `Your edits to #${q.id} are saved as the current draft.`, kind: 'ok' }); load() }
    return true
  }

  async function act(q, verb) {
    const draft = draftOf(q)
    let body = {}
    if (verb === 'retry' && hasUnsaved(q)) {
      // Redraft must never throw the reviewer's work away: save it, then rewrite FROM it.
      setBusyId(q.id)
      const base = edits[q.id]
      if (!(await saveEdits(q, true))) { setBusyId(null); return }
      setNote({ text: `Your edits to #${q.id} are saved. Redrafting from them with the current rules (about a minute)…`, kind: '' })
      const r = await api(`/questions/${encodeURIComponent(q.id)}/amend`, { method: 'POST', body: { answer: base, instruction: KEEP_EDITS } })
      setBusyId(null)
      setNote(r.ok && r.data && r.data.ok
        ? { text: `New draft for #${q.id} written from your edits, with the current rules. Your own version is kept in the draft history.`, kind: 'ok' }
        : { text: `Your edits are saved, but the redraft failed: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
      load()
      return
    }
    if (verb === 'retry' && draft.answer && !window.confirm(`Redraft #${q.id}? The engineer writes a NEW answer from scratch, with the current rules and knowledge. It does not start from the current draft. The current draft stays in the draft history, where you can restore it.`)) return
    if (verb === 'approve') {
      const edited = edits[q.id]
      if (editing[q.id] && edited != null && edited.trim() && edited !== draft.answer) body = { edited_text: edited }
    }
    if (verb === 'close') {
      const reason = window.prompt(`Close question #${q.id}? It leaves the queue and gets no answer. Reason (optional), e.g. duplicate, answered elsewhere:`, '')
      if (reason === null) return
      body = { close: true, reason }
    }
    setBusyId(q.id)
    const route = verb === 'close' ? 'reject' : verb
    const r = await api(`/questions/${encodeURIComponent(q.id)}/${route}`, { method: 'POST', body })
    setBusyId(null)
    if (r.ok) {
      if (verb === 'approve') setNote(approveMessage(q.id, r.data, !!body.edited_text))
      else if (verb === 'retry') setNote({ text: `Question #${q.id} is being redrafted with the current rules; the new draft replaces the old one in about a minute.`, kind: 'ok' })
      else if (verb === 'reject') setNote({ text: `Draft for #${q.id} rejected. The question stays open in the queue: write the answer, tell the engineer what to change, or redraft.`, kind: 'ok' })
      else if (verb === 'close') setNote({ text: `Question #${q.id} closed. Find it under Closed to reopen it.`, kind: 'ok' })
      else if (verb === 'reopen') setNote({ text: `Question #${q.id} is back in the queue.`, kind: 'ok' })
      else setNote({ text: `Question #${q.id} updated.`, kind: 'ok' })
      setEditing(e => ({ ...e, [q.id]: false }))
      load()
    } else setNote({ text: `Could not ${verb} question #${q.id}: ${r.error}`, kind: 'error' })
  }

  const toolbar = _jsxs('div', { style: { ...cardStyle, display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }, children: [
    _jsx('span', { style: sectionTitle, children: `Review queue (${shown.length})` }),
    _jsx('span', { style: { flex: 1 } }),
    ...Object.entries(REVIEW_FILTERS).map(([k, f]) => _jsx('button', { style: { ...btn(filter === k), padding: '3px 10px' }, onClick: () => setFilter(k), children: f.label }, k)),
  ] })

  const card = (q) => {
    const d = draftOf(q)
    const hasDraft = !!d.answer
    const busy = busyId === q.id
    const isEditing = !!editing[q.id]
    const unposted = q.status === 'approved'
    const redrafting = isRedrafting(q)
    const closed = q.status === 'rejected'
    return _jsxs('div', { style: cardStyle, children: [
      _jsxs('div', { style: { display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '8px' }, children: [
        _jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: C.strong }, children: `#${q.id}` }),
        _jsx('span', { style: pill(STATUS_COLOR[q.status] || C.muted), children: STATUS_LABEL[q.status] || q.status || '—' }),
        q.channel_mode && _jsx('span', { style: pill(MODE_COLOR[q.channel_mode] || C.muted), children: `${q.channel_mode} mode` }),
        q.product && _jsx('span', { style: pill(C.info), children: `${q.product}${q.version ? ' ' + q.version : ''}` }),
        q.category && _jsx('span', { style: pill(C.muted), children: q.category }),
        d.needsHuman && _jsx('span', { style: { ...pill(C.warn), fontSize: '13px', fontWeight: 700, padding: '4px 12px' }, children: '⚠ needs human' }),
        q.parent_question_id && _jsx('span', { style: { ...pill(C.info), fontWeight: 700 }, title: 'a reply from the asker in the thread of an answered question; the answer is posted in the same thread',
          children: `↩ follow-up to #${q.parent_question_id}: ${q.followup_kind === 'simplify' ? 'asked for a simpler answer' : 'new question'}` }),
        q.acknowledged_at && _jsx('span', { style: pill(C.ok), title: 'the asker was told the question is seen', children: `👋 acknowledged ${shortTime(q.acknowledged_at)}` }),
        d.confidence != null && _jsx(ConfidenceBadge, { value: d.confidence }),
        _jsx('span', { style: { flex: 1 } }),
        _jsx('span', { style: hint, children: `${q.author || 'unknown'} · ${shortTime(q.received_at)}` }),
      ] }),
      _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: 'Question' }),
      _jsx('div', { style: { fontSize: '13px', color: C.text, whiteSpace: 'pre-wrap', marginBottom: '10px' }, children: q.text || '' }),
      _jsx(Screenshots, { q }),
      q.status === 'escalated' && _jsx('div', { style: { fontSize: '13px', fontWeight: 700, color: C.danger, border: `2px solid ${C.danger}`, borderRadius: '6px', padding: '6px 10px', marginBottom: '8px' }, children: 'Still open: the draft was rejected or the engineer asked for a person. Edit and approve it, tell the engineer what to change, redraft, or acknowledge the asker.' }),
      hasDraft
        ? _jsxs('div', { children: [
            redrafting && _jsx('div', { style: { fontSize: '13px', fontWeight: 700, color: C.warn, border: `2px solid ${C.warn}`, borderRadius: '6px', padding: '6px 10px', marginBottom: '8px' }, children: '⟳ Redrafting with the current rules… The previous draft is shown below; the new one replaces it in about a minute. This page refreshes on its own.' }),
            _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: `${redrafting ? 'Previous draft' : 'Draft answer'}${d.version ? ` (version ${d.version})` : ''}` }),
            isEditing
              ? _jsxs('div', { children: [
                  _jsx(AnswerEditor, { id: `vse-edit-${q.id}`, value: edits[q.id] ?? d.answer, onChange: v => setEdits(e => ({ ...e, [q.id]: v })),
                    onNote: t => setNote({ text: t, kind: '' }) }),
                  _jsx(TeachRow, { product: q.product, questionId: q.id, onNote: t => setNote({ text: t, kind: 'ok' }), onSaved: () => window.dispatchEvent(new CustomEvent('vse-guidance-changed')) }),
                ] })
              : _jsx('div', { className: 'vse-md', title: 'shown as it will look in Teams', style: { fontSize: '13px', lineHeight: 1.5, color: C.text, background: C.bg, border: `1px solid ${C.border}`, borderRadius: '6px', padding: '4px 12px' }, dangerouslySetInnerHTML: { __html: markdownToHtml(d.answer) } }),
            _jsx(VerificationPanel, { v: d.verification }),
            _jsxs('div', { style: { marginTop: '8px', fontSize: '12px' }, children: [
              _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: d.links.length ? 'Learn more links (posted under the answer)' : 'Learn more links: none (no cited public doc)' }),
              d.links.length > 0 && _jsx('ul', { style: { margin: 0, paddingLeft: '18px' }, children: d.links.map((l, i) => _jsx('li', { children: _jsx('a', { href: l.url, target: '_blank', rel: 'noreferrer noopener', style: { color: C.accent }, children: l.title || l.url }) }, i)) }),
            ] }),
            _jsx(DraftHistory, { q, onNote: setNote, onDone: load }, `hist-${q.id}-${q.latest_draft_id || ''}`),
            !unposted && !redrafting && !closed && _jsx(AmendPanel, { q, baseText: isEditing ? (edits[q.id] ?? d.answer) : d.answer, onNote: setNote,
              onDone: () => { setEditing(e => ({ ...e, [q.id]: false })); setEdits(e => { const n = { ...e }; delete n[q.id]; return n }); load() } }),
            _jsxs('div', { style: { marginTop: '8px' }, children: [
              _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: `Citations (${d.citations.length})` }),
              d.citations.length > 0
                ? _jsx('ul', { style: { margin: 0, paddingLeft: '18px', fontSize: '11px', color: C.muted }, children: d.citations.map((c, i) => _jsx('li', { style: { marginBottom: '2px' }, children: _jsx(Citation, { c }) }, i)) })
                : _jsx('div', { style: { ...hint, fontStyle: 'italic' }, children: 'No citation: this draft is not grounded in retrieved knowledge.' }),
            ] }),
          ] })
        : _jsx('div', { style: { ...hint, fontStyle: 'italic' }, children: q.status === 'unparsed' ? 'The answerer replied without usable JSON, so there is no draft to approve. Retry it, reject it or answer by hand.' : 'No draft yet: the pipeline has not answered this question.' }),
      !redrafting && _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '12px', flexWrap: 'wrap' }, children: [
        unposted && _jsx('button', { style: btn(true), disabled: busy, onClick: () => act(q, 'approve'), title: 'post the approved answer to its Teams thread again', children: busy ? 'Working…' : 'Retry post' }),
        !unposted && !closed && hasDraft && _jsx('button', { style: btn(true), disabled: busy, onClick: () => act(q, 'approve'), children: busy ? 'Working…' : (isEditing ? 'Approve with edits' : 'Approve') }),
        !unposted && !closed && hasDraft && _jsx('button', { style: btn(false), disabled: busy, onClick: () => { setEditing({ ...editing, [q.id]: !isEditing }); if (!isEditing && edits[q.id] == null) setEdits({ ...edits, [q.id]: d.answer }) }, children: isEditing ? 'Cancel edit' : 'Edit' }),
        q.status === 'unparsed' && _jsx('button', { style: btn(hasDraft ? false : true), disabled: busy, onClick: () => act(q, 'retry'), title: 'queue this question again so the answer loop retries it', children: busy ? 'Working…' : 'Retry' }),
        !unposted && !closed && isEditing && _jsx('button', { style: btn(false), disabled: busy || !hasUnsaved(q), onClick: () => saveEdits(q), title: 'keep your text as the current draft without approving it', children: '💾 Save edits' }),
        !unposted && !closed && hasDraft && ['review', 'drafted', 'escalated'].includes(String(q.status || '')) && _jsx('button', { style: btn(false), disabled: busy, onClick: () => act(q, 'retry'),
          title: hasUnsaved(q) ? 'save your edits, then rewrite from them with the current rules' : 'write a NEW answer from scratch with the current rules (the current draft stays in the history)',
          children: busy ? 'Working…' : (hasUnsaved(q) ? 'Redraft keeping my edits' : 'Redraft from scratch') }),
        !unposted && !closed && hasDraft && q.status !== 'escalated' && _jsx('button', { style: btn(false, C.danger), disabled: busy, onClick: () => act(q, 'reject'), title: 'reject this draft; the question stays open in the queue', children: 'Reject draft' }),
        !unposted && !closed && _jsx('button', { style: btn(false, C.danger), disabled: busy, onClick: () => act(q, 'close'), title: 'no answer needed (duplicate, spam, answered elsewhere): remove it from the queue', children: 'Close question' }),
        closed && _jsx('button', { style: btn(true), disabled: busy, onClick: () => act(q, 'reopen'), children: busy ? 'Working…' : 'Reopen' }),
        !unposted && !closed && _jsx(AckRow, { q, onNote: setNote, onDone: load }),
      ] }),
    ] }, q.id)
  }

  return _jsxs('div', { children: [
    _jsx(Notice, { ...note }),
    toolbar,
    questions === null
      ? _jsx('div', { style: hint, children: 'Loading…' })
      : shown.length === 0
        ? _jsx('div', { style: cardStyle, children: _jsx('div', { style: hint, children: 'Nothing waiting here.' }) })
        : shown.map(card),
    _jsx(GuidanceSection, {}),
    _jsx(CandidatesSection, {}),
  ] })
}

// Expert replies the poller saw in a question's thread. Promote writes one into
// the product's knowledge as an approved answer (approver = its author).
function CandidatesSection() {
  const [items, setItems] = useState(null)
  const [busyId, setBusyId] = useState(null)
  const [note, setNote] = useState({ text: '', kind: '' })

  const load = useCallback(async () => {
    const r = await api('/candidates?status=open')
    if (r.ok) setItems(listOf(r.data, 'candidates'))
    else { setItems([]); setNote({ text: `Could not load candidates: ${r.error}`, kind: 'error' }) }
  }, [])
  useEffect(() => { load() }, [load])

  async function act(c, verb) {
    setBusyId(c.id)
    const r = await api(`/candidates/${encodeURIComponent(c.id)}/${verb}`, { method: 'POST', body: {} })
    setBusyId(null)
    if (r.ok) { setNote({ text: `Candidate #${c.id} ${verb === 'promote' ? 'promoted to an approved answer' : 'dismissed'}.`, kind: 'ok' }); load() }
    else setNote({ text: `Could not ${verb} candidate #${c.id}: ${r.error}`, kind: 'error' })
  }

  return _jsxs('div', { style: { marginTop: '20px' }, children: [
    _jsx('div', { style: { ...cardStyle, ...sectionTitle, marginBottom: '12px' }, children: `Expert replies to learn from${items ? ` (${items.length})` : ''}` }),
    _jsx(Notice, { ...note }),
    items === null
      ? _jsx('div', { style: hint, children: 'Loading…' })
      : items.length === 0
        ? _jsx('div', { style: cardStyle, children: _jsx('div', { style: hint, children: 'None yet. After an answer is posted, if a colleague replies in the same Teams thread with a correction or a better answer, that reply appears here. Promote it to make it an approved answer the engineer reuses, or dismiss it.' }) })
        : items.map(c => _jsxs('div', { style: cardStyle, children: [
            _jsxs('div', { style: { display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '8px' }, children: [
              _jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: C.strong }, children: `Candidate #${c.id}` }),
              c.product && _jsx('span', { style: pill(C.info), children: `${c.product}${c.version ? ' ' + c.version : ''}` }),
              c.question_id != null && _jsx('span', { style: pill(C.muted), children: `question #${c.question_id}` }),
              _jsx('span', { style: { flex: 1 } }),
              _jsx('span', { style: hint, children: `${c.author || 'unknown'} · ${shortTime(c.created_at)}` }),
            ] }),
            _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: 'Question' }),
            _jsx('div', { style: { fontSize: '12px', color: C.muted, whiteSpace: 'pre-wrap', marginBottom: '8px' }, children: c.question_text || '(question not found)' }),
            _jsx('div', { style: { ...hint, marginBottom: '2px' }, children: 'Expert reply' }),
            _jsx('div', { style: { fontSize: '13px', color: C.text, whiteSpace: 'pre-wrap', background: C.bg, border: `1px solid ${C.border}`, borderRadius: '6px', padding: '10px' }, children: c.text || '' }),
            _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '12px' }, children: [
              _jsx('button', { style: btn(true), disabled: busyId === c.id, onClick: () => act(c, 'promote'), children: busyId === c.id ? 'Working…' : 'Promote' }),
              _jsx('button', { style: btn(false, C.danger), disabled: busyId === c.id, onClick: () => act(c, 'dismiss'), children: 'Dismiss' }),
            ] }),
          ] }, c.id)),
  ] })
}

// ═══════════════════════════ Knowledge ═══════════════════════════
// The 'Knowledge packs' card registers external knowledge packs (pack id -> local
// checkout path) in the app settings store (GET /settings, PUT /settings/packs) and
// shows each pack's health (GET /packs/health: product, version, FAQ count, errors).
// A channel's pack is then picked from these on the Channels tab.
function KnowledgePacksCard({ onNote }) {
  // rows: [{pack_id, path}]; health keyed by pack_id after a validate.
  const [rows, setRows] = useState(null)
  const [health, setHealth] = useState({})   // {pack_id: {ok, product, product_version, faq_count, has_golden, error, ingest, ingested}}
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState({}) // {pack_id: true} while its knowledge loads

  const load = useCallback(async () => {
    const [s, h] = await Promise.all([api('/settings'), api('/packs/health')])
    const packs = (s.ok && s.data && s.data.settings && s.data.settings.packs) || {}
    setRows(Object.entries(packs).map(([pack_id, path]) => ({ pack_id, path })))
    if (h.ok) {
      const byId = {}
      for (const p of listOf(h.data, 'packs')) byId[p.pack_id] = p
      setHealth(byId)
    }
  }, [])
  useEffect(() => { load() }, [load])

  const setRow = (i, k) => (e) => { const next = rows.slice(); next[i] = { ...next[i], [k]: e.target.value }; setRows(next) }
  const addRow = () => setRows([...(rows || []), { pack_id: '', path: '' }])
  const removeRow = (i) => setRows(rows.filter((_, j) => j !== i))

  async function loadKnowledge(id) {
    setLoading((m) => ({ ...m, [id]: true }))
    const r = await api(`/packs/${encodeURIComponent(id)}/ingest`, { method: 'POST', body: {} })
    setLoading((m) => { const n = { ...m }; delete n[id]; return n })
    const rec = r.data && r.data.ingest
    if (!r.ok || (r.data && r.data.error)) {
      onNote({ text: `Could not load ${id}: ${(r.data && r.data.error) || r.error}`, kind: 'error' })
    } else if (rec && rec.errors && rec.errors.length) {
      onNote({ text: `${id}: loaded with issues — ${rec.errors.join('; ')}`, kind: 'error' })
    } else {
      const c = (rec && rec.counts) || {}
      onNote({ text: `${id}: loaded ${c.faq || 0} FAQ${c.docs ? `, ${c.docs} docs` : ''}${c.codemap ? `, ${c.codemap} codemap` : ''}.`, kind: 'ok' })
    }
    load()
  }

  async function save() {
    const packs = {}
    for (const r of rows || []) {
      const id = String(r.pack_id || '').trim(); const p = String(r.path || '').trim()
      if (!id && !p) continue
      if (!id || !p) { onNote({ text: 'Each pack needs both an id and a local path.', kind: 'error' }); return }
      if (packs[id]) { onNote({ text: `Duplicate pack id ${id}.`, kind: 'error' }); return }
      packs[id] = p
    }
    setBusy(true)
    const r = await api('/settings/packs', { method: 'PUT', body: { packs } })
    setBusy(false)
    if (!r.ok || (r.data && r.data.error)) { onNote({ text: `Could not save packs: ${(r.data && r.data.error) || r.error}`, kind: 'error' }); return }
    onNote({ text: 'Knowledge packs saved.', kind: 'ok' })
    load()
  }

  const healthLine = (id) => {
    const h = health[id]
    if (!h) return _jsx('span', { style: { color: C.muted }, children: 'not validated yet' })
    if (!h.ok) return _jsx('span', { style: { color: C.danger }, children: h.error || 'invalid pack' })
    const base = `${h.product} ${h.product_version} · ${h.faq_count} FAQ${h.has_golden ? ' · golden' : ' · no golden'}`
    const rec = h.ingest
    let ingest
    if (!rec) ingest = _jsx('span', { style: { color: C.danger }, children: ' · not loaded — press Load knowledge' })
    else {
      const c = rec.counts || {}
      const parts = [`${c.faq || 0} FAQ`]
      if (c.docs) parts.push(`${c.docs} docs`)
      if (c.codemap) parts.push(`${c.codemap} codemap`)
      const errs = (rec.errors && rec.errors.length) ? ` · errors: ${rec.errors.join('; ')}` : ''
      ingest = _jsx('span', { style: { color: errs ? C.danger : C.ok },
        children: ` · loaded ${parts.join(', ')}${rec.last_ingest_at ? ` at ${shortTime(rec.last_ingest_at)}` : ''}${errs}` })
    }
    return _jsxs('span', { children: [_jsx('span', { style: { color: C.ok }, children: base }), ingest] })
  }

  return _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: 'Knowledge packs' }),
    _jsx('div', { style: { fontSize: '12px', color: C.text, lineHeight: 1.6, marginBottom: '8px' }, children: 'Register each product knowledge pack by its id and the local path to its checked-out git repo. To serve two versions of one product, check the pack out at each tag into its own folder and register each under a version-suffixed id (e.g. kirocrew-0.9.0, kirocrew-0.11.0). Channels on the Channels tab pick their pack from this list.' }),
    rows === null
      ? _jsx('div', { style: hint, children: 'Loading…' })
      : _jsxs('div', { children: [
          rows.length === 0 ? _jsx('div', { style: { ...hint, marginBottom: '8px' }, children: 'No packs registered. Add one below.' }) : null,
          ...rows.map((r, i) => _jsxs('div', { style: { display: 'grid', gridTemplateColumns: '200px 1fr auto', gap: '8px', alignItems: 'center', marginBottom: '6px' }, children: [
            _jsx('input', { style: inputStyle, placeholder: 'pack id (e.g. kirocrew-0.11.0)', value: r.pack_id, onChange: setRow(i, 'pack_id') }),
            _jsx('input', { style: { ...inputStyle, ...mono }, placeholder: '/abs/path/to/vse-knowledge/kirocrew', value: r.path, onChange: setRow(i, 'path') }),
            _jsx('button', { style: btn(false, C.danger), onClick: () => removeRow(i), title: 'remove', children: 'Remove' }),
          ] }, i)),
          ...rows.map((r, i) => r.pack_id ? _jsxs('div', { style: { ...hint, marginLeft: '2px', marginBottom: '4px', display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }, children: [
            _jsxs('span', { children: [`${r.pack_id}: `, healthLine(r.pack_id)] }),
            (health[r.pack_id] && health[r.pack_id].ok)
              ? _jsx('button', { style: btn(false), disabled: !!loading[r.pack_id],
                  onClick: () => loadKnowledge(r.pack_id),
                  title: 'load this pack\u2019s FAQ (and docs/codemap when a worktree is pinned) into the store',
                  children: loading[r.pack_id] ? 'Loading…' : 'Load knowledge' })
              : null,
          ] }, `h${i}`) : null),
          _jsxs('div', { style: { display: 'flex', gap: '8px', marginTop: '10px' }, children: [
            _jsx('button', { style: btn(true), disabled: busy, onClick: save, children: busy ? 'Saving…' : 'Save packs' }),
            _jsx('button', { style: btn(false), onClick: addRow, children: 'Add pack' }),
            _jsx('button', { style: btn(false), onClick: load, title: 'reload and re-validate', children: 'Validate' }),
          ] }),
        ] }),
  ] })
}

// GAP: the backend exposes no knowledge-source route yet (no GET/POST /knowledge),
// so the sources the answerer retrieves passages from cannot be listed or managed
// from here. This page is an informational stub plus the pinned versions table
// (GET /versions), which IS served and is what every answer is grounded against.
// Replace the stub card once a /knowledge route exists.
function KnowledgePage() {
  const [versions, setVersions] = useState(null)
  const [note, setNote] = useState({ text: '', kind: '' })

  const load = useCallback(async () => {
    const r = await api('/versions')
    if (r.ok) setVersions(listOf(r.data, 'versions'))
    else { setVersions([]); setNote({ text: `Could not load versions: ${r.error}`, kind: 'error' }) }
  }, [])
  useEffect(() => { load() }, [load])

  const stub = _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: 'Knowledge sources' }),
    _jsx('div', { style: { fontSize: '12px', color: C.text, lineHeight: 1.6 }, children: 'Every draft is grounded in two kinds of context: knowledge passages retrieved for the question (each carried as a citation), and files the answerer reads from a git worktree pinned to the asker\u2019s product version. An answer that the context does not support is flagged needs human instead of guessed.' }),
    _jsx('div', { style: { ...hint, marginTop: '8px' }, children: 'Managing knowledge sources from this page is not available yet: the app backend has no knowledge route.' }),
  ] })

  const table = _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: `Pinned versions${versions ? ` (${versions.length})` : ''}` }),
    versions === null
      ? _jsx('div', { style: hint, children: 'Loading…' })
      : versions.length === 0
        ? _jsx('div', { style: hint, children: 'No version pinned yet.' })
        : _jsxs('table', { style: { width: '100%', borderCollapse: 'collapse', fontSize: '12px', color: C.text }, children: [
            _jsx('thead', { children: _jsxs('tr', { children: ['Product', 'Version', 'Commit', 'Default', 'Pinned'].map(h => _jsx('th', { style: th, children: h }, h)) }) }),
            _jsx('tbody', { children: versions.map((v, i) => _jsxs('tr', { children: [
              _jsx('td', { style: { ...td, fontWeight: 500 }, children: v.product || '—' }),
              _jsx('td', { style: td, children: v.version || '—' }),
              _jsx('td', { style: { ...td, fontFamily: 'var(--mono)', fontSize: '11px' }, title: v.commit_sha || '', children: v.commit_sha ? String(v.commit_sha).slice(0, 12) : '—' }),
              _jsx('td', { style: td, children: v.is_default ? _jsx('span', { style: pill(C.ok), children: 'default' }) : '' }),
              _jsx('td', { style: { ...td, color: C.muted, whiteSpace: 'nowrap' }, children: shortTime(v.created_at) }),
            ] }, `${v.product}-${v.version}-${i}`)) }),
          ] }),
  ] })

  return _jsxs('div', { children: [_jsx(Notice, { ...note }), _jsx(KnowledgePacksCard, { onNote: setNote }), stub, table] })
}

// ═══════════════════════════ Stats ═══════════════════════════
// GET /stats?days=&channel= : `summary` (the window), `groups` (per channel and
// product), `knowledge_gaps`, plus the all-time fields (totals, questions_by_status,
// review_verdicts, drafts, usage). GET /golden: the last golden-set runs.
const STAT_LABELS = {
  total_questions: 'Questions', questions: 'Questions', channels: 'Channels', drafts: 'Drafts', reviews: 'Reviews',
  approved: 'Approved', rejected: 'Rejected', posted: 'Posted', escalated: 'Escalated', unparsed: 'Unparsed',
  approval_rate: 'Approval rate', avg_confidence: 'Avg confidence', needs_human_rate: 'Needs human rate',
  input_tokens: 'Input tokens', output_tokens: 'Output tokens', cost_usd: 'Cost', total_cost_usd: 'Total cost',
  questions_by_status: 'All-time questions by status', review_verdicts: 'All-time review verdicts', source_usage: 'Source usage (retrieval hits)',
}
const statLabel = (k) => STAT_LABELS[k] || String(k).replace(/_/g, ' ').replace(/^\w/, c => c.toUpperCase())
function statValue(k, v) {
  if (typeof v === 'number') {
    if (/cost|usd/i.test(k)) return `$${v.toFixed(v !== 0 && Math.abs(v) < 1 ? 4 : 2)}`
    if (/rate|ratio|pct|confidence/i.test(k) && v >= 0 && v <= 1) return `${Math.round(v * 100)}%`
    if (/minutes/i.test(k)) return `${v} min`
    return Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2)
  }
  if (typeof v === 'boolean') return v ? 'yes' : 'no'
  if (v == null || v === '') return '—'
  return String(v)
}
const isNumberMap = (v) => v && typeof v === 'object' && !Array.isArray(v) && Object.values(v).length > 0 && Object.values(v).every(x => typeof x === 'number')

function StatCard({ label, value, sub }) {
  return _jsxs('div', { style: { ...cardStyle, marginBottom: 0 }, children: [
    _jsx('div', { style: { ...hint, marginBottom: '6px' }, children: label }),
    _jsx('div', { style: { fontSize: '22px', fontWeight: 600, color: C.strong }, children: value }),
    sub && _jsx('div', { style: { ...hint, marginTop: '4px' }, children: sub }),
  ] })
}

function BarCard({ title, map, valueKey = '' }) {
  if (!isNumberMap(map)) return null
  const rows = Object.entries(map).sort((a, b) => b[1] - a[1])
  const max = Math.max(...rows.map(([, n]) => Math.abs(n)), 1)
  return _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: title }),
    ...rows.map(([name, n]) => _jsxs('div', { style: { display: 'grid', gridTemplateColumns: '140px 1fr 70px', gap: '8px', alignItems: 'center', fontSize: '12px', marginBottom: '6px' }, children: [
      _jsx('span', { style: { color: C.text, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, title: name, children: name }),
      _jsx('div', { style: { background: tint(C.muted, 12), borderRadius: '4px', height: '8px' }, role: 'presentation', children:
        _jsx('div', { style: { width: `${Math.round((Math.abs(n) / max) * 100)}%`, background: STATUS_COLOR[name] || C.accent, borderRadius: '4px', height: '8px' } }) }),
      _jsx('span', { style: { color: C.muted, textAlign: 'right' }, children: statValue(valueKey, n) }),
    ] }, name)),
  ] })
}

// cols: [[key, header], ...]; a key's name drives its formatting (see statValue).
function StatTable({ title, rows, cols, empty, render = {} }) {
  return _jsxs('div', { style: cardStyle, children: [
    _jsx('div', { style: sectionTitle, children: title }),
    !rows || rows.length === 0
      ? _jsx('div', { style: hint, children: empty })
      : _jsx('div', { style: { overflowX: 'auto' }, children: _jsxs('table', { style: { width: '100%', borderCollapse: 'collapse', fontSize: '12px', color: C.text }, children: [
          _jsx('thead', { children: _jsx('tr', { children: cols.map(([k, h]) => _jsx('th', { style: th, children: h }, k)) }) }),
          _jsx('tbody', { children: rows.map((row, i) => _jsx('tr', { children: cols.map(([k]) => _jsx('td', { style: td, children: render[k] ? render[k](row) : statValue(k, row[k]) }, k)) }, i)) }),
        ] }) }),
  ] })
}

const GROUP_COLS = [
  ['channel_id', 'Channel'], ['product', 'Product'], ['mode', 'Mode'], ['volume', 'Questions'], ['answered_rate', 'Answered'],
  ['auto_posts', 'Auto posts'], ['reviewed_posts', 'Reviewed posts'], ['median_minutes_to_post', 'Median to post'],
  ['approval_rate', 'Approval'], ['edit_rate', 'Edit'], ['likes', 'Likes'], ['dislikes', 'Dislikes'],
  ['escalations', 'Escalations'], ['unparsed', 'Unparsed'], ['credits', 'Credits'], ['credits_per_question', 'Credits / question'],
]
const GAP_COLS = [['question_id', '#'], ['received_at', 'Received'], ['product', 'Product'], ['text', 'Question'], ['top_score', 'Top score'], ['reason', 'Why']]
const GOLDEN_COLS = [['started_at', 'Started'], ['model', 'Answer model'], ['version', 'Version'], ['passed', 'Passed'], ['score', 'Score'], ['avg_ms', 'Avg time'], ['avg_grounded', 'Grounded (Qwen check)'], ['flags', 'Check result'], ['escalation', 'Escalations right']]
const goldenSummary = row => (row.summary && typeof row.summary === 'object' ? row.summary : {})
const LOCAL_ANSWER_MODEL = 'ollama:qwen3.8:27b'

function StatsPage() {
  const [days, setDays] = useState(7)
  const [channel, setChannel] = useState('')
  const [channels, setChannels] = useState([])
  const [stats, setStats] = useState(null)
  const [golden, setGolden] = useState(null)
  const [note, setNote] = useState({ text: '', kind: '' })

  const load = useCallback(async () => {
    const qs = `?days=${days}${channel ? `&channel=${encodeURIComponent(channel)}` : ''}`
    const [s, g, c] = await Promise.all([api(`/stats${qs}`), api('/golden'), api('/channels')])
    if (s.ok) { setStats(s.data || {}); setNote({ text: '', kind: '' }) }
    else { setStats({}); setNote({ text: `Could not load stats: ${s.error}`, kind: 'error' }) }
    setGolden(g.ok ? listOf(g.data, 'runs') : [])
    if (c.ok) setChannels(listOf(c.data, 'channels'))
  }, [days, channel])
  useEffect(() => { load() }, [load])

  const toolbar = _jsxs('div', { style: { ...cardStyle, display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }, children: [
    _jsx('span', { style: { ...sectionTitle, marginBottom: 0 }, children: 'Statistics' }),
    _jsx('span', { style: { flex: 1 } }),
    _jsx('label', { style: labelStyle, htmlFor: 'vse-stats-channel', children: 'Channel' }),
    _jsxs('select', { id: 'vse-stats-channel', style: { ...inputStyle, width: 'auto' }, value: channel, onChange: e => setChannel(e.target.value), children: [
      _jsx('option', { value: '', children: 'All channels' }),
      ...channels.map(ch => _jsx('option', { value: String(ch.id), children: `#${ch.id} ${ch.name ? `${ch.name} · ` : ''}${ch.product || ''} (${ch.mode || '—'})` }, ch.id)),
    ] }),
    ...[7, 30].map(n => _jsx('button', { style: { ...btn(days === n), padding: '3px 10px' }, 'aria-pressed': days === n, onClick: () => setDays(n), children: `${n} days` }, n)),
  ] })

  if (stats === null) return _jsxs('div', { children: [toolbar, _jsx('div', { style: hint, children: 'Loading…' })] })

  const s = stats.summary || {}
  const fmtCredits = v => (typeof v === 'number' ? v.toFixed(v >= 10 ? 1 : 2) : '—')
  const cards = [
    ['Questions', statValue('volume', s.volume)],
    ['Answered', statValue('answered_rate', s.answered_rate), `${statValue('answered', s.answered)} posted or approved`],
    ['Posts', statValue('posts', s.posts), `${statValue('auto_posts', s.auto_posts)} auto · ${statValue('reviewed_posts', s.reviewed_posts)} reviewed`],
    ['Median time to post', statValue('median_minutes_to_post', s.median_minutes_to_post)],
    ['Approval rate', statValue('approval_rate', s.approval_rate), `${statValue('reviews', s.reviews)} reviews`],
    ['Edit rate', statValue('edit_rate', s.edit_rate), 'share of approvals edited'],
    ['Likes / dislikes', `${statValue('likes', s.likes)} / ${statValue('dislikes', s.dislikes)}`],
    ['Escalations', statValue('escalations', s.escalations), 'drafts that need a human'],
    ['Unparsed', statValue('unparsed', s.unparsed), 'replies without usable JSON'],
    ['Credits', stats.credits_available === false ? 'n/a' : fmtCredits(s.credits),
      stats.credits_available === false ? 'Kiro Crew usage telemetry not readable'
        : `${fmtCredits(s.credits_per_question)} / question · ${fmtCredits(s.credits_per_answered)} / answered · ${fmtCredits(stats.credits_other)} other runs (golden, Improve)`],
  ]
  const summaryGrid = _jsx('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(190px, 1fr))', gap: '12px', marginBottom: '12px' }, children:
    cards.map(([label, value, sub]) => _jsx(StatCard, { label, value, sub }, label)) })

  const totals = stats.totals || {}
  const usage = stats.usage || {}
  const allTime = _jsxs('div', { children: [
    _jsx('div', { style: { ...sectionTitle, margin: '20px 0 8px' }, children: 'All time' }),
    _jsx('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(170px, 1fr))', gap: '12px', marginBottom: '12px' }, children: [
      ...Object.entries(totals).map(([k, v]) => _jsx(StatCard, { label: statLabel(k), value: statValue(k, v) }, k)),
      ...Object.entries(usage).map(([k, v]) => _jsx(StatCard, { label: statLabel(k), value: statValue(k, v) }, `usage-${k}`)),
    ] }),
    _jsx(BarCard, { title: statLabel('questions_by_status'), map: stats.questions_by_status }),
    _jsx(BarCard, { title: statLabel('review_verdicts'), map: stats.review_verdicts }),
  ] })

  const gapRender = {
    text: row => _jsx('span', { style: { whiteSpace: 'pre-wrap' }, children: row.text || '' }),
    received_at: row => shortTime(row.received_at),
    top_score: row => (typeof row.top_score === 'number' ? row.top_score.toFixed(4) : '—'),
  }
  const goldenRender = {
    started_at: row => shortTime(row.started_at),
    finished_at: row => shortTime(row.finished_at),
    passed: row => `${row.passed ?? '—'} / ${row.total ?? '—'}`,
    score: row => (typeof row.score === 'number' ? (row.score <= 1 ? `${Math.round(row.score * 100)}%` : row.score.toFixed(2)) : '—'),
    model: row => row.model || 'agent default',
    avg_ms: row => { const s = goldenSummary(row); return s.avg_ms != null ? `${(s.avg_ms / 1000).toFixed(0)} s` : '—' },
    avg_grounded: row => { const s = goldenSummary(row); return s.avg_grounded != null ? `${Math.round(s.avg_grounded * 100)}% (${s.verified})` : '—' },
    flags: row => { const s = goldenSummary(row); return s.verified != null ? `${s.flag_ok ?? 0} ok · ${s.flag_check ?? 0} check` : '—' },
    escalation: row => { const s = goldenSummary(row); return s.escalation_total ? `${s.escalation_right} / ${s.escalation_total}` : '—' },
  }
  async function runGolden(models, label) {
    const r = await api('/golden/run', { method: 'POST', body: { models } })
    if (r.ok) setNote({ text: `${label} started. Each question takes about 1 minute, so a run of 28 takes about 30 minutes per model. Reload this page to see the results.`, kind: 'ok' })
    else setNote({ text: `Could not start the golden run: ${r.error}`, kind: 'error' })
  }
  const goldenBar = _jsxs('div', { style: { ...cardStyle, display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }, children: [
    _jsx('span', { style: sectionTitle, children: 'Golden set: cloud or local?' }),
    _jsx('span', { style: { flex: 1 } }),
    _jsx('button', { style: btn(false), onClick: () => runGolden([''], 'Cloud run'), children: 'Run with cloud model' }),
    _jsx('button', { style: btn(false), onClick: () => runGolden([LOCAL_ANSWER_MODEL], 'Local run'), children: 'Run with local Qwen 3.8' }),
    _jsx('button', { style: btn(true), onClick: () => runGolden(['', LOCAL_ANSWER_MODEL], 'Comparison (cloud, then local)'), children: 'Compare both' }),
  ] })

  return _jsxs('div', { children: [
    _jsx(Notice, { ...note }),
    toolbar,
    _jsx('div', { style: { ...hint, margin: '-4px 0 10px' }, children: `Questions received in the last ${stats.days || days} days${stats.since ? ` (since ${shortTime(stats.since)})` : ''}.` }),
    summaryGrid,
    _jsx(StatTable, { title: 'Per channel and product', rows: stats.groups, cols: GROUP_COLS, empty: 'No question in this window.', render: { mode: row => row.mode ? _jsx('span', { style: pill(MODE_COLOR[row.mode] || C.muted), children: row.mode }) : '—' } }),
    _jsx(BarCard, { title: statLabel('source_usage'), map: s.source_usage }),
    _jsx(StatTable, { title: `Knowledge gaps (top score below ${stats.gap_score_threshold ?? 0.0155}, or needs a human)`, rows: stats.knowledge_gaps, cols: GAP_COLS, empty: 'No knowledge gap in this window.', render: gapRender }),
    goldenBar,
    _jsx(StatTable, { title: 'Golden-set runs (last 10)', rows: golden, cols: GOLDEN_COLS, empty: 'No golden-set run yet.', render: goldenRender }),
    allTime,
  ] })
}

// ═══════════════════════════ Shell ═══════════════════════════
const TABS = [
  { id: 'review', label: 'Review', Page: ReviewPage },
  { id: 'channels', label: 'Channels', Page: ChannelsPage },
  { id: 'knowledge', label: 'Knowledge', Page: KnowledgePage },
  { id: 'stats', label: 'Stats', Page: StatsPage },
]

export default function VirtualSupportEngineer() {
  const [tab, setTab] = useState('review')
  const [reloadKey, setReloadKey] = useState(0)   // bump to remount the page = reload its data
  const current = TABS.find(t => t.id === tab) || TABS[0]

  const header = _jsxs('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px', flexWrap: 'wrap', gap: '10px' }, children: [
    _jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: '10px' }, children: [
      _jsxs('svg', { width: 20, height: 20, viewBox: '0 0 24 24', fill: 'none', stroke: C.accent, strokeWidth: 2, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': 'true', children: [
        _jsx('path', { d: 'M3 18v-6a9 9 0 0 1 18 0v6' }),
        _jsx('path', { d: 'M21 19a2 2 0 0 1-2 2h-1v-6h3zM3 19a2 2 0 0 0 2 2h1v-6H3z' }),
      ] }),
      _jsx('h2', { style: { margin: 0, fontSize: '18px', color: C.text }, children: 'Virtual Support Engineer' }),
    ] }),
    _jsxs('div', { role: 'tablist', 'aria-label': 'Virtual Support Engineer pages', style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }, children: [
      ...TABS.map(t => _jsx('button', { role: 'tab', 'aria-selected': tab === t.id, style: btn(tab === t.id), onClick: () => setTab(t.id), children: t.label }, t.id)),
      _jsx('button', { style: btn(false), onClick: () => setReloadKey(k => k + 1), title: 'reload this page\u2019s data', children: '\u21bb Refresh' }),
    ] }),
  ] })

  return _jsxs('div', { style: { width: '100%', minWidth: 0, boxSizing: 'border-box', maxWidth: '1200px', margin: '0 auto', padding: '16px', fontFamily: 'var(--font-body)', color: C.text, background: C.bg }, children: [
    header,
    _jsx('div', { role: 'tabpanel', children: _jsx(current.Page, {}, `${current.id}-${reloadKey}`) }),
  ] })
}
