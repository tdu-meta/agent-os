// Exercise the actual client script. The DOM is minimal; --binary uses real loopback HTTP.
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync,mkdtempSync,rmSync} from 'node:fs'
import {runInNewContext} from 'node:vm'
import {resolve} from 'node:path'
import {tmpdir} from 'node:os'
import {once} from 'node:events'
import {spawn} from 'node:child_process'
import {createServer} from 'node:http'
import {setTimeout as delay} from 'node:timers/promises'

const html=readFileSync(new URL('../runtime/Agent-OS-Runtime/web/harness.html', import.meta.url),'utf8')
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1]
const submit={preventDefault(){}}
const until=async fn=>{
 const end=Date.now()+4000
 while(!fn()){assert.ok(Date.now()<end,'UI did not reach expected state');await delay(20)}
}
function page(fetch,confirm=()=>true){
 class E{
  children=[];value='';textContent=''
  replaceChildren(){this.children=[]}
  append(x){this.children.push(x)}
  add(x){this.children.push(x)}
  setAttribute(k,v){this[k]=v}
  showModal(){this.visible=true}
  close(){this.visible=false}
 }
 const els=Object.fromEntries([...html.matchAll(/ id="([^"]+)"/g)].map(m=>[m[1],new E()]))
 const doc={getElementById:id=>els[id],createElement:tag=>Object.assign(new E(),{tag})}
 const context={document:doc,window:{addEventListener(){},confirm},crypto,AbortController,AbortSignal,URLSearchParams,
   Option:class{constructor(text,value){Object.assign(this,{text,value})}},
   TextEncoder,TextDecoder,fetch,setTimeout}
 runInNewContext(script,context)
 return els
}
async function client(key,fetch,confirm){
 const els=page(fetch,confirm)
 els.key.value=key
 await els.login.onsubmit(submit)
 await until(()=>els.state.textContent==='已连接')
 return els
}
test('Login recovers from a stalled Host without confusing it with an invalid token',async()=>{
 let request
 const c=page((path,init)=>new Promise((resolve,reject)=>{
  assert.equal(path,'/api/me')
  assert.ok(init.signal)
  request={resolve,reject}
 }))
 c.key.value='fake-key'
 const login=c.login.onsubmit(submit)
 assert.equal(c.connect.disabled,true)
 assert.equal(c.key.value,'')
 request.reject(new DOMException('timeout','TimeoutError'))
 await login
 assert.equal(c.connect.disabled,false)
 assert.match(c.loginError.textContent,/超时/)
 c.key.value='second-attempt'
 const retry=c.login.onsubmit(submit)
 request.resolve({ok:false,status:401})
 await retry
 assert.equal(c.connect.disabled,false)
 assert.match(c.loginError.textContent,/令牌无效/)
})
const feed=e=>e.feed.children.map(row=>row.children.find(x=>x.tag==='p')?.textContent)
test('Host token stays out of storage and URLs. Retry keeps the request ID.',async()=>{
 assert.doesNotMatch(html,/localStorage|sessionStorage|innerHTML|document\.cookie/)
 const sent=[]
 const c=await client('fake-key',async(path,init)=>{
  assert.ok(!path.includes('fake-key'))
  assert.equal(init.headers.Authorization,'Bearer fake-key')
  assert.equal(init.redirect,'error')
  if(path.includes('/events?'))return new Promise(()=>{})
  const current={node:'host',model:'gpt'}
  const data=path.includes('placement')?{...current,available:true,options:[current],runs:[]}:
    path.includes('/me')?{user_id:'a',role:'user'}:[]
  if(path==='/api/children'){
   sent.push(JSON.parse(init.body))
   if(sent.length===1)throw new Error('lost reply')
  }
  return {ok:true,json:async()=>data}
 })
 c.text.value='please review'
 c.mode.onclick()
 await c.compose.onsubmit(submit)
 assert.ok(c.notice.textContent)
 await c.compose.onsubmit(submit)
 assert.deepEqual(sent[0],sent[1])
 assert.equal(sent[0].session,'Reviewer')
 assert.equal(c.text.value,'')
 c.leave.onclick()
 assert.equal(c.key.value,'')
 assert.equal(c.sessions.children.length,0)
})

test('Reply delegation protects drafts, waits for confirmation and ignores stale actions',async()=>{
 const text='  会议记录\n受阻也算未完成。\n'
 const writes=[]
 let first=true,replace=false
 const c=await client('fake-key',async(path,init)=>{
  const current={node:'local-demo',model:'demo-A'}
  let data=[]
  if(init.method==='POST')writes.push([path,JSON.parse(init.body)])
  if(path.includes('placement'))data={...current,available:true,options:[current],runs:[]}
  if(path.includes('/me'))data={user_id:'a',role:'user'}
  if(path.includes('/events?')){
   if(!first)return new Promise(()=>{})
   first=false
   data=[text,'字'.repeat(5500)].map((text,i)=>({session:'main',seq:i+1,stage:'answer',text}))
  }
  return {ok:true,json:async()=>data}
 },()=>replace)
 const actions=()=>c.feed.children.flatMap(r=>r.children).filter(x=>x.textContent==='用此回复派发')
 await until(()=>actions().length===2)
 const [draft,oversize]=actions()
 c.text.value='原草稿'
 draft.onclick()
 assert.equal(c.text.value,'原草稿')
 replace=true
 oversize.onclick()
 assert.match(c.notice.textContent,/16 KB/)
 assert.equal(c.text.value,'原草稿')
 draft.onclick()
 assert.equal(c.text.value,text)
 assert.equal(c.childName.value,'Reviewer')
 assert.equal(c.send.textContent,'确认派发')
 assert.equal(writes.length,0)
 await c.compose.onsubmit(submit)
 assert.equal(writes[1][0],'/api/children')
 assert.equal(writes[1][1].text,text)
 assert.equal(writes[1][1].session,'Reviewer')
 c.switch.value='other';c.switch.onchange()
 c.text.value='新会话'
 draft.onclick()
 assert.equal(c.text.value,'新会话')
 c.leave.onclick()
})

if(process.argv[2]==='--binary')test('Delegate, disconnect, resume on second client and switch models', {timeout:20000},async t=>{
 const calls=[]
 let release, releaseFourth
 const fourth=new Promise(done=>{releaseFourth=done})
 const gate=new Promise(done=>{release=done})
 const model=createServer(async(req,res)=>{
  let raw=''
  for await(const chunk of req)raw+=chunk
  calls.push(JSON.parse(raw))
  if(calls.length===1)await gate
  if(calls.length===4)await fourth
  const body=JSON.stringify({choices:[{message:{role:'assistant',content:'response '+calls.length}}]})
  res.writeHead(200,{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body),'Connection':'close'})
  res.end(body)
 })
 model.listen(0,'127.0.0.1')
 await once(model,'listening')
 const port=model.address().port
 const accounts=['admin','user'].map(role=>({user_id:role,role,token:crypto.randomUUID().replaceAll('-','')+crypto.randomUUID().replaceAll('-','')}))
 const key=accounts[0].token
 const folder=mkdtempSync(resolve(tmpdir(),'aos-m12-'))
 const routes=[{node:'Docker',model:'GPT',port},{node:'Mac',model:'GPT',port},{node:'Mac',model:'Spark',port}]
 const host=spawn(resolve(process.argv[3]),[],{cwd:folder,env:{PORT:'0',AGENT_OS_DB:resolve(folder,'host.db'),
   AGENT_OS_ACCOUNTS:JSON.stringify(accounts),AGENT_OS_MODEL_OWNER:'admin',AGENT_OS_MODEL_PORT:String(port),
   AGENT_OS_MODEL_NAME:'demo',AGENT_OS_MODEL_ROUTES:JSON.stringify(routes)},stdio:['ignore','pipe','inherit']})
 const clients=[]
 t.after(async()=>{
  release();releaseFourth()
  for(const c of clients)c.leave.onclick()
  if(host.exitCode===null&&host.signalCode===null){const done=once(host,'close');host.kill();await done}
  model.close()
  rmSync(folder,{recursive:true,force:true})
 })
 const [chunk]=await once(host.stdout,'data')
 const origin=chunk.toString().match(/http:\/\/127\.0\.0\.1:\d+/)[0]
 const http=(path,opts)=>fetch(origin+path,opts)
 assert.equal((await http('/api/sessions')).status,401)
 assert.equal((await http('/harness')).status,200)
 const a=await client(key,http);clients.push(a)
 a.node.value='Docker';a.node.onchange()
 a.mode.onclick()
 a.text.value='count blocked'
 await a.compose.onsubmit(submit)
 await until(()=>calls.length===1&&a.jobs.children.some(r=>r.children.some(b=>b.textContent==='取消任务')))
 a.leaveMobile.onclick()
 release()
 const b=await client(key,http);clients.push(b)
 await until(()=>feed(b).includes('response 1'))
 assert.equal(feed(b).filter(t=>t==='response 1').length,1)
 assert.ok(b.switch.children.some(s=>s.value==='Reviewer'))
 b.switch.value='Reviewer';b.switch.onchange()
 await until(()=>feed(b).includes('response 1'))
 // Explicitly seed the artifact with the first answer, as the user would.
 const buttonSave=b.feed.children.flatMap(r=>r.children).find(x=>x.textContent==='保存为 review.md')
 await buttonSave.onclick()
 assert.equal(b.file.hidden,false)
 b.file.onclick()
 assert.equal(b.content.textContent,'response 1')
 b.closeFile.onclick()
 b.node.value='Mac';b.node.onchange()
 b.text.value='followup'
 await b.compose.onsubmit(submit)
 await until(()=>feed(b).includes('response 2'))
 b.model.value='Spark';b.text.value='list IDs'
 await b.compose.onsubmit(submit)
 await until(()=>feed(b).includes('response 3'))
 assert.deepEqual(calls.map(c=>c.model),['GPT','GPT','Spark'])
 assert.equal(b.title.textContent,'Reviewer')
 const snapshot=await (await http('/api/checkpoint?session=Reviewer',{headers:{Authorization:'Bearer '+key}})).json()
 assert.equal(snapshot.review_md,'response 1')
 for(const c of calls.slice(1)){
  const context=JSON.parse(c.messages[0].content)
  assert.equal(context.review_md,'response 1')
  assert.equal(context.session_note,'count blocked')
 }
 b.text.value='cancel this task'
 await b.compose.onsubmit(submit)
 const cancel=()=>b.jobs.children.flatMap(r=>r.children).find(x=>x.textContent==='取消任务')
 await until(()=>calls.length===4&&cancel())
 const button=cancel()
 await button.onclick({target:button})
 await until(()=>feed(b).some(text=>text.includes('任务已取消')))
 releaseFourth()
 assert.ok(!feed(b).includes('response 4'))
})
