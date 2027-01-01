// node --test tests/voice.test.mjs
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'

test('hands-free, interrupt, provider isolation and fallback', async () => {
  const source = readFileSync(new URL('../src/agent/voice.js', import.meta.url), 'utf8')
  const nodes = {}, utterances = [], requests = [], inputs = []
  const element = () => ({
    value: '', checked: true, classList: {add(){}, remove(){}},
    append(){}, add(option){this.value ||= option.value}, replaceChildren(){}
  })
  const get = id => nodes[id] ??= element()
  const context = vm.createContext({
    document: { getElementById:get, createElement:element, addEventListener(){} },
    window: {
      addEventListener(){},
      SpeechRecognition: class { start(){inputs.push(this)} abort(){} },
      speechSynthesis: { cancel(){}, speak(s){utterances.push(s)} }
    },
    crypto:webcrypto, TextDecoderStream, Blob, AbortController,
    history:{replaceState(){}}, location:{hash:'#test'}, navigator:{language:'en-US'},
    Option: class {constructor(_,value){this.value=value}},
    SpeechSynthesisUtterance: class {constructor(text){this.text=text}},
    setTimeout, clearTimeout,
    async fetch(path, init) {
      if (path === '/providers') return Response.json({providers:['fake','chatgpt']})
      requests.push(JSON.parse(init.body))
      return new Response('{"text":"One sentence."}\n{"done":true}\n')
    }
  })
  vm.runInContext(source, context)
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
  await wait(20)
  get('talk').onclick()
  const speak = text => {
    const mic = inputs.at(-1)
    mic.onresult({results:[{isFinal:true,0:{transcript:text}}]})
    mic.onend()
  }
  speak('hello')
  await wait(20)
  assert.equal(utterances[0].text, 'One sentence.')
  utterances[0].onend()
  await wait(520)
  assert.equal(inputs.length,2)
  speak('go on')
  await wait(20)
  assert.deepEqual(requests[1].history,['hello','One sentence.','go on'])
  get('talk').onclick()
  utterances[1].onend()
  await wait(520)
  assert.equal(inputs.length,3)
  get('provider').value='chatgpt'
  get('provider').onchange()
  get('draft').value='new topic'
  get('compose').onsubmit({preventDefault(){}})
  await wait(20)
  assert.deepEqual(requests[2],{provider:'chatgpt',history:['new topic']})
  get('stop').onclick()
})
