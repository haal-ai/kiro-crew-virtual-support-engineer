import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

// Execute the production editor with a small hook/element harness. No browser,
// network, microphone, React install, or gateway is required for these unit tests.
const source = fs.readFileSync(new URL('../ui/index.mjs', import.meta.url), 'utf8')
const editorSource = source.slice(source.indexOf('const MIC_DEVICE_KEY'), source.indexOf('// Same Markdown subset'))
function editor({ text = 'Original answer', response, media = true, micError, recorderError } = {}) {
  let value = text, cursor = 0
  const slots = [], requests = [], notes = [], tracks = []
  let recorder
  const stream = { getTracks: () => [{ stop: () => tracks.push('stopped') }] }
  class Recorder {
    static isTypeSupported() { return true }
    constructor(s) { if (recorderError === 'constructor') throw Error('unsupported'); this.stream = s; this.state = 'inactive'; recorder = this }
    start() { if (recorderError === 'start') throw Error('failed'); this.state = 'recording' }
    stop() {
      this.state = 'inactive'
      this.ondataavailable({ data: new Blob(['audio'.repeat(40)]) })
      this.finished = this.onstop()
    }
  }
  const context = vm.createContext({
    useState(initial) {
      const i = cursor++
      if (!(i in slots)) slots[i] = initial
      return [slots[i], next => { slots[i] = next }]
    },
    useRef(initial) {
      const i = cursor++
      if (!(i in slots)) slots[i] = { current: initial }
      return slots[i]
    },
    useEffect() {},
    _jsx: (type, props) => ({ type, props }),
    _jsxs: (type, props) => ({ type, props }),
    C: {}, inputStyle: {}, API: '/api/apps/virtual-support-engineer',
    navigator: { mediaDevices: media ? { getUserMedia: async () => { if (micError) throw { name: micError }; return stream } } : undefined },
    MediaRecorder: media ? Recorder : undefined,
    localStorage: { getItem: () => '' },
    window: { dispatchEvent() {} }, CustomEvent: class {}, Blob, FormData,
    fetch: async (url, options) => {
      requests.push({ url, options })
      if (response) return response(url, options)
      return { ok: true, json: async () => ({ changed: true, text: 'Clear answer' }) }
    },
  })
  vm.runInContext(editorSource, context)
  const all = n => n && typeof n === 'object' ? [n, ...[n.props?.children].flat(2).flatMap(all)] : []
  const render = () => {
    cursor = 0
    context.editorProps = { value, onChange: v => { value = v }, onNote: n => notes.push(n) }
    return all(vm.runInContext('AnswerEditor(editorProps)', context))
  }
  const button = label => render().find(n => n.type === 'button' && n.props.children === label)
  return { button, render, requests, notes, tracks, get recorder() { return recorder }, get value() { return value }, type(v) { value = v; render() } }
}

test('both existing voice editors expose field-level improvement', () => {
  const e = editor()
  assert.ok(e.button('Improve wording'))
  assert.equal((source.match(/_jsx\(AnswerEditor,/g) || []).length, 2)
  assert.ok(!source.includes('showImprove: false'))
})

test('improvement directly replaces typed field text with only a wording request', async () => {
  const e = editor()
  const button = e.button('Improve wording')
  assert.ok(button)
  assert.equal(button.props.type, 'button')
  await button.props.onClick()
  assert.equal(e.value, 'Clear answer')
  assert.deepEqual(e.requests.map(r => r.url), ['/api/apps/virtual-support-engineer/wording'])
  assert.deepEqual(JSON.parse(e.requests[0].options.body), { text: 'Original answer' })
})

test('empty input cannot be improved, even if invoked programmatically', async () => {
  const e = editor({ text: '   ' })
  const b = e.button('Improve wording')
  assert.equal(b.props.disabled, true)
  await b.props.onClick()
  assert.equal(e.requests.length, 0)
})

for (const [name, response] of [
  ['HTTP failure', async () => ({ ok: false, status: 503 })],
  ['network failure', async () => { throw Error('offline') }],
  ['service error payload', async () => ({ ok: true, json: async () => ({ error: 'failed', changed: true, text: 'Wrong' }) })],
  ['malformed replacement', async () => ({ ok: true, json: async () => ({ changed: true, text: {} }) })],
  ['empty replacement', async () => ({ ok: true, json: async () => ({ changed: true, text: '   ' }) })],
]) test(`${name} preserves text`, async () => {
  const e = editor({ response })
  await e.button('Improve wording').props.onClick()
  assert.equal(e.value, 'Original answer')
})

test('pending improvement never overwrites newer typing', async () => {
  let finish
  const e = editor({ response: () => new Promise(resolve => { finish = resolve }) })
  const pending = e.button('Improve wording').props.onClick()
  e.type('New typing')
  finish({ ok: true, json: async () => ({ changed: true, text: 'Old rewrite' }) })
  await pending
  assert.equal(e.value, 'New typing')
})

test('dictation uses text labels, appends editable transcription and never submits', async () => {
  const e = editor({ response: async () => ({ ok: true, json: async () => ({ text: 'Dictated addition' }) }) })
  assert.equal(e.button('Dictate').props.type, 'button')
  await e.button('Dictate').props.onClick()
  assert.equal(e.button('Stop dictation').props.type, 'button')
  e.button('Stop dictation').props.onClick()
  await e.recorder.finished
  assert.equal(e.value, 'Original answer\n\nDictated addition')
  assert.deepEqual(e.requests.map(r => r.url), ['/api/stt/transcribe'])
  assert.ok(e.tracks.length)
})

test('unsupported recording preserves text and offers typing fallback', async () => {
  const e = editor({ media: false })
  await e.button('Dictate').props.onClick()
  assert.equal(e.value, 'Original answer')
  assert.match(e.notes.at(-1), /not supported.*typ/i)
  assert.ok(e.button('Dictate'))
})

test('existing Simpler English action stays available', () => {
  assert.match(source, /onClick: \(\) => apply\(SIMPLER_ENGLISH\)/)
})


test('permission denial leaves text editable and reports the refusal', async () => {
  const e = editor({ micError: 'NotAllowedError' })
  await e.button('Dictate').props.onClick()
  assert.equal(e.value, 'Original answer')
  assert.match(e.notes.at(-1), /refused/)
  assert.equal(e.button('Dictate').props.disabled, false)
})

for (const recorderError of ['constructor', 'start']) test(`recorder ${recorderError} failure releases microphone and resets controls`, async () => {
  const e = editor({ recorderError })
  await e.button('Dictate').props.onClick()
  assert.equal(e.value, 'Original answer')
  assert.ok(e.tracks.length)
  assert.equal(e.button('Dictate').props.disabled, false)
})

test('failed transcription keeps typed text and resets controls', async () => {
  const e = editor({ response: async () => ({ ok: false, status: 503, json: async () => ({ error: 'unavailable' }) }) })
  await e.button('Dictate').props.onClick()
  e.button('Stop dictation').props.onClick()
  await e.recorder.finished
  assert.equal(e.value, 'Original answer')
  assert.equal(e.button('Dictate').props.disabled, false)
  assert.ok(e.tracks.length)
})


test('long wording replacements retain the final section without a word cap', async () => {
  const text = 'The worker is currently waiting for the next message. '.repeat(40) + '\n\nFinal section: keep `tool --safe`.'
  const rewritten = text.replaceAll('is currently waiting', 'is waiting')
  const e = editor({ text, response: async () => ({ ok: true, json: async () => ({ ok: true, changed: true, text: rewritten }) }) })
  await e.button('Improve wording').props.onClick()
  assert.equal(JSON.parse(e.requests[0].options.body).text, text)
  assert.equal(e.value, rewritten)
  assert.ok(e.value.split(/\s+/).length > 250)
})
