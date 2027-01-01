'use strict'
const $ = id => document.getElementById(id)
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition
const synth = window.speechSynthesis
const token = location.hash.slice(1)
history.replaceState(null, '', '/')
const headers = { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' }
const statusText = text => { $('state').textContent = text }
let epoch = 0, mic, turn, memory = [], timer, paired = false

function bubble(who, text, mine = false) {
  const article = document.createElement('article')
  if (mine) article.className = 'you'
  const name = document.createElement('b')
  name.textContent = who
  const content = document.createElement('span')
  content.textContent = text
  article.append(name, content)
  $('log').append(article)
  scrollDown()
  return content
}

function scrollDown() {
  $('log').scrollTop = $('log').scrollHeight
}

function stop() {
  epoch++
  clearTimeout(timer)
  if (mic) {
    const old = mic
    mic = null
    old.abort()
  }
  if (turn) {
    fetch('/stop/' + turn.id, { method: 'POST', headers, keepalive: true }).catch(() => {})
    turn.controller.abort()
    turn = null
  }
  synth?.cancel()
  $('talk').classList.remove('live')
  $('talk').textContent = Recognition ? 'Talk' : 'Type below'
  $('partial').textContent = ''
  statusText(paired ? 'Ready' : 'Open the private link from TempleDB')
}

function listen() {
  if (!paired || !Recognition || document.hidden) return
  stop()
  const id = epoch
  const input = mic = new Recognition()
  input.lang = navigator.language || 'en-US'
  input.continuous = false
  input.interimResults = true
  let final = '', failure = ''
  input.onresult = event => {
    if (id !== epoch) return
    const parts = Array.from(event.results)
    final = parts.filter(p => p.isFinal).map(p => p[0].transcript).join(' ').trim()
    $('partial').textContent = parts.map(p => p[0].transcript).join(' ')
  }
  input.onerror = event => { failure = event.error }
  input.onend = () => {
    if (id !== epoch) return
    mic = null
    if (final && !failure) return send(final)
    stop()
    statusText(failure ? 'Microphone: ' + failure + '. Tap to retry or type.' : 'No speech heard. Tap to retry.')
  }
  try {
    input.start()
    $('talk').classList.add('live')
    $('talk').textContent = 'Finish'
    statusText('Listening…')
  } catch {
    mic = null
    statusText('Microphone unavailable. Type below.')
  }
}

async function send(text) {
  text = text.trim()
  if (!text || !paired) return
  if (text.length > 4000) return statusText('Please shorten this message.')
  stop()
  const id = epoch, provider = $('provider').value
  const current = turn = { id: crypto.randomUUID().replaceAll('-', ''), controller: new AbortController() }
  bubble('You', text, true)
  const reply = bubble(provider, '')
  statusText('Thinking…')
  if (Recognition) $('talk').textContent = 'Interrupt'
  let answer = '', buffer = '', pending = 0, finished = false, speechFailed = false

  function settle() {
    if (epoch !== id || pending || !finished) return
    $('talk').textContent = Recognition ? 'Talk' : 'Type below'
    statusText(speechFailed ? 'Audio unavailable. Read the reply above.' : 'Ready')
    if (!speechFailed && $('auto').checked && Recognition) {
      timer = setTimeout(() => { if (epoch === id && $('auto').checked) listen() }, 450)
    }
  }

  function say(line) {
    if (!synth || !$('speak').checked || !line.trim() || speechFailed) return
    const speech = new SpeechSynthesisUtterance(line)
    speech.lang = navigator.language || 'en-US'
    pending++
    statusText('Speaking…')
    speech.onend = () => { pending--; settle() }
    speech.onerror = () => { speechFailed = true; pending--; settle() }
    synth.speak(speech)
  }

  try {
    const context = [...memory, text]
    while (context.length > 1 && new Blob([JSON.stringify(context)]).size > 60000) context.splice(0, 2)
    const result = await fetch('/turn/' + current.id, {
      method: 'POST', headers, signal: current.controller.signal,
      body: JSON.stringify({ provider, history: context })
    })
    if (!result.ok) throw Error(result.status === 409 ? 'Still stopping. Please retry.' :
      result.status === 401 ? 'Reopen the private link.' : 'Could not start this turn.')
    const reader = result.body.pipeThrough(new TextDecoderStream()).getReader()
    let lines = '', done = false
    while (true) {
      const chunk = await reader.read()
      if (epoch !== id) return
      if (chunk.done) break
      lines += chunk.value
      const rows = lines.split('\n')
      lines = rows.pop()
      for (const row of rows) {
        const event = JSON.parse(row)
        if (event.error) throw Error(event.error)
        if (event.done) done = true
        if (!event.text) continue
        answer += event.text
        reply.textContent = answer
        scrollDown()
        buffer += event.text
        while (buffer.length) {
          const sentence = buffer.match(/^.{1,190}?[.!?](?:\s+|$)/s)
          if (!sentence && buffer.length < 190) break
          const space = buffer.lastIndexOf(' ', 190)
          const n = sentence ? sentence[0].length : space > 0 ? space : 190
          say(buffer.slice(0, n))
          buffer = buffer.slice(n)
        }
      }
    }
    if (!done || !answer.trim()) throw Error('Reply interrupted. Try again.')
    turn = null
    memory = [...context, answer.slice(0, 8000)].slice(-16)
    say(buffer)
    finished = true
    settle()
  } catch (error) {
    if (epoch !== id) return
    stop()
    statusText(error.message)
    if (!reply.textContent) reply.textContent = 'No reply'
  }
}

$('talk').onclick = () => mic ? mic.stop() : listen()
$('stop').onclick = stop
$('reset').onclick = $('provider').onchange = () => {
  stop()
  memory = []
  $('draft').value = ''
  $('log').replaceChildren()
}
$('compose').onsubmit = event => {
  event.preventDefault()
  if (paired) {
    send($('draft').value)
    $('draft').value = ''
  }
}
$('speak').onchange = () => { if (!$('speak').checked) synth?.cancel() }
document.addEventListener('visibilitychange', () => { if (document.hidden) stop() })
window.addEventListener('pagehide', stop)

async function connect() {
  try {
    const result = await fetch('/providers', { headers })
    if (!result.ok) throw Error()
    const { providers, model } = await result.json()
    for (const name of providers) $('provider').add(new Option(name + (model ? ' · ' + model : ''), name))
    paired = true
    $('send').disabled = false
    $('talk').disabled = $('auto').disabled = !Recognition
    $('speak').checked = !!synth
    $('speak').disabled = !synth
    stop()
    if (!Recognition) statusText('Speech recognition unavailable. Use keyboard dictation or type.')
  } catch {
    statusText('Reopen the private link printed by TempleDB.')
  }
}
connect()
