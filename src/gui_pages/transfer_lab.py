"""Bridge the local TempleDB operator UI to BZA's loopback-only job API."""
import json
import re
import urllib.error
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from gui_helpers import _base

router = APIRouter()
DEPLOYMENTS = {'preview':8775,'stable':8776}
PROFILES = ('cpu-check','single-gpu','dual-gpu')


def local(request):
    host = request.headers.get('host','')
    if not (request.client and request.client.host in ('127.0.0.1','::1')
            and re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\])(:\d+)?',host)):
        raise HTTPException(403,'Open TempleDB on loopback')
    if request.method=='POST' and (request.headers.get('origin')!=f'{request.url.scheme}://{host}'
                                  or request.headers.get('x-bza-launch')!='paired'):
        raise HTTPException(403,'Use the local launch form')


def call(channel, body=None):
    if channel not in DEPLOYMENTS:
        raise HTTPException(404,'Unknown deployment')
    origin = 'http://127.0.0.1:'+str(DEPLOYMENTS[channel])
    req = urllib.request.Request(origin+('/api/train' if body else '/api/training'),
            data=json.dumps(body).encode() if body else None,
            headers={'Content-Type':'application/json','Origin':origin})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=8) as reply:
            result = json.load(reply)
        return JSONResponse(result,headers={'Cache-Control':'no-store'})
    except urllib.error.HTTPError as e:
        if e.code==400:
            raise HTTPException(400,json.load(e).get('error','Launch failed')) from e
        raise HTTPException(502,f'What answers on port {DEPLOYMENTS[channel]} is another program, '
                            'or a lab without paired training') from e
    except ValueError as e:
        raise HTTPException(502,f'What answers on port {DEPLOYMENTS[channel]} is not the lab') from e
    except OSError as e:
        raise HTTPException(503,'Start the local BZA lab for this deployment') from e


@router.get('/transfer-lab/{channel}/status')
def status(request: Request,channel: str):
    local(request)
    return call(channel)


@router.post('/transfer-lab/{channel}/launch')
def launch(request: Request,channel: str,body: dict):
    local(request)
    source = body.get('source')
    if (not isinstance(source,str) or not re.fullmatch('[0-9a-f]{32}',source)
            or body.get('profile') not in PROFILES):
        raise HTTPException(400,'Choose a lesson and training profile')
    return call(channel,dict(source=source,profile=body['profile']))


@router.get('/transfer-lab')
def page(request: Request):
    local(request)
    return _base('Transfer Lab',PAGE,'transfer_lab')


PAGE = """
<h1>Transfer Lab</h1>
<p>Compare a candidate lesson (M) with no lesson (N), a worked example (E), and M's own words shuffled (S). Every adapter starts from the same weights and takes the same test without hints.</p>
<div style="display:flex;gap:12px;margin:18px 0;align-items:center;flex-wrap:wrap">
<label>Deployment <select id="lab-channel"><option>preview</option><option>stable</option></select></label>
<a id="lab-open" href="http://127.0.0.1:8775/">Practice and lessons ↗</a>
<span id="lab-version"></span></div>
<div role="status" id="lab-update" style="color:#ffce82"></div>
<form id="lab-form" style="display:grid;gap:12px;max-width:700px;margin:20px 0">
<label>Frozen trial or lesson <select required style="width:100%" id="lab-source"></select></label>
<label>Hardware <select id="lab-profile">
<option value="cpu-check">CPU check · tiny random model · 1 seed</option>
<option value="single-gpu">One GPU · 5 seeds, one arm at a time</option>
<option value="dual-gpu">Two GPUs · 5 seeds, two arms at a time</option>
</select></label>
<button disabled id="lab-launch">Launch paired run</button></form>
<p id="lab-message" role="alert"></p>
<div id="lab-jobs"></div>
<script>
(()=>{
 const get=k=>document.getElementById('lab-'+k)
 const add=(parent,tag,text)=>{const n=document.createElement(tag);n.textContent=text;parent.append(n);return n}
 const pp=x=>(100*x).toFixed(1)+' pp'
 const span=c=>c?' (95% '+pp(c[0])+' to '+pp(c[1])+')':''
 let busy=false,serial=0
 const opened=new Set()
 async function refresh(){
  const id=++serial, channel=get('channel').value
  try{
   const r=await fetch('/transfer-lab/'+channel+'/status',{cache:'no-store'})
   const data=await r.json()
   if(id!==serial)return
   if(!r.ok)throw Error(data.detail)
   const rel=data.release
   get('version').textContent=rel.channel+' · '+rel.current.slice(0,10)
   get('update').textContent=rel.error||(rel.available?'Update available · '+rel.available.slice(0,10)+' · in BZA run python lab/release.py '+rel.channel+' update then restart serve':'')
   const list=get('source'),before=list.value
   list.replaceChildren()
   for(const s of data.sources)add(list,'option',s.author+' · '+s.title+' · '+s.id.slice(0,8)).value=s.id
   if(data.sources.some(s=>s.id===before))list.value=before
   get('launch').disabled=busy||!list.value||data.jobs.some(j=>['starting','running'].includes(j.phase))
   const pane=get('jobs');pane.replaceChildren()
   if(!list.value)add(pane,'p','Save a lesson in Practice or run bza-lab invent.')
   for(const job of data.jobs){
    const panel=add(pane,'section','')
    panel.style='padding:18px 0;border-top:1px solid #394050'
    add(panel,'h2',job.profile+' · '+job.phase)
    add(panel,'p',job.id+' · source '+job.source.slice(0,8)+(job.revision?' · code '+job.revision.slice(0,12):''))
    if(job.error)add(panel,'p',job.error+' · see run.log in the job directory')
    const arms=document.createElement(job.result?'details':'div')
    if(job.result){
     add(arms,'summary',job.arms.length+' arms')
     arms.open=opened.has(job.id)
     arms.ontoggle=()=>opened[arms.open?'add':'delete'](job.id)
    }
    for(const a of job.arms){
     const row=add(arms,'div',a.seed+' / '+a.arm+' · '+a.phase+' '+(a.total?a.done+'/'+a.total:'')+
      (a.losses.length?' · loss '+a.losses.at(-1).toFixed(4):''))
     if(a.total){const bar=add(row,'progress','');bar.max=a.total;bar.value=a.done}
     if(a.transfer && job.profile!=='cpu-check')add(row,'p','Structural · base '+(100*a.baseline.structural).toFixed(1)+'% → adapter '+(100*a.transfer.structural).toFixed(1)+'%')
    }
    if(job.result){
     if(job.profile==='cpu-check')add(panel,'p','Pipeline check completed. Random weights cannot establish learning.')
     else{
      const res=job.result
      add(panel,'h3','M − E '+pp(res.delta)+span(res.against?.E?.ci95)+' · after unrelated practice '+pp(res.retained))
      if(res.checks){
       for(const[k,c]of Object.entries(res.against))if(k!=='E')add(panel,'p','M − '+(k==='N'?'no lesson ':'shuffled words ')+pp(c.mean)+span(c.ci95))
       add(panel,'p','M over the untrained model '+pp(res.learned.M.mean)+span(res.learned.M.ci95))
       const failed=Object.entries(res.checks).filter(([,ok])=>!ok).map(([k])=>k.replaceAll('_',' '))
       add(panel,'p',res.screen?'Passed the screen. Repeat on new seeds before believing it.':'Did not pass: '+failed.join(', '))
      }else add(panel,'p','Older run without controls or uncertainty. Do not read this as evidence.')
      for(const p of job.result.pairs)add(arms,'p',p.seed+' · M − E structural '+pp(p.transfer.structural)+' · boundary '+pp(p.transfer.gate)+' · unrelated '+pp(p.transfer.ordering))
     }
    }
    panel.append(arms)
   }
  }catch(e){if(id===serial){get('launch').disabled=true;get('jobs').textContent=e.message+' · retrying'}}
 }
 get('channel').onchange=()=>{
  get('open').href='http://127.0.0.1:'+(get('channel').value==='stable'?8776:8775)+'/'
  for(const k of ['source','jobs','message','version','update'])get(k).replaceChildren()
  get('launch').disabled=true;refresh()
 }
 get('form').onsubmit=async e=>{
  e.preventDefault()
  if(busy||get('launch').disabled)return
  busy=true;get('launch').disabled=true
  try{
   const r=await fetch('/transfer-lab/'+get('channel').value+'/launch',{method:'POST',
    headers:{'Content-Type':'application/json','X-BZA-Launch':'paired'},
    body:JSON.stringify({source:get('source').value,profile:get('profile').value})})
   const v=await r.json()
   get('message').textContent=r.ok?'Started '+v.id:v.detail
  }catch(e){get('message').textContent=e.message}
  finally{busy=false;refresh()}
 }
 refresh();setInterval(refresh,3000)
})()
</script>
"""
