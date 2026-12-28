// node --test checks/m4.mjs [set AGENT_OS_ROOT to override the runtime location]
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {runInNewContext} from 'node:vm'
import {readFileSync} from 'node:fs'
import {resolve} from 'node:path'
import {fileURLToPath} from 'node:url'
const root = process.env.AGENT_OS_ROOT || fileURLToPath(new URL('../runtime/Agent-OS-Runtime/', import.meta.url))
const script = readFileSync(resolve(root,'web/index.html'),'utf8').match(/<script>([\s\S]*?)<\/script>/)[1]
function client(previous='A',fetch,{mobile=false,href='http://localhost:8787',Socket,uuid}={}) {
  const nodes={}, sockets=[]
  let resume,nextId=0
  class Element {
    children=[]; value=''
    append(x){ this.children.push(x); x.remove=()=>{this.children=this.children.filter(c=>c!==x)} }
    prepend(x){ this.children.unshift(x) }
    add(x){this.append(x)}
    replaceChildren(){this.children=[]}
    querySelectorAll(tag){return this.children.filter(x=>x.tag===tag)}
    classList={add(){},remove(){}}
  }
  class WebSocket {
    constructor(url){this.url=url;sockets.push(this)}
    close(){}
    emit(seq,session='A',stage='delivered'){this.onmessage({data:JSON.stringify({seq,session,at:0,task:1,role:'Worker',stage,text:session+seq})})}
  }
  const ctx={URL,URLSearchParams,WebSocket:Socket||WebSocket,fetch,AbortSignal,crypto:{randomUUID:uuid||(()=>String(++nextId))},
    Option:class{constructor(text,value){this.text=text;this.value=value}},
    location:{href},window:{addEventListener(){},matchMedia:()=>({matches:mobile})},
    document:{getElementById:id=>nodes[id]??=new Element(),createElement:tag=>Object.assign(new Element(),{tag})},
    localStorage:{getItem:()=>previous,setItem:(_,v)=>previous=v},
    setTimeout:fn=>resume=fn,clearTimeout:()=>resume=null}
  runInNewContext(script,ctx)
  return {nodes,socket:()=>sockets.at(-1),switchTo:name=>nodes.sessions.onchange({target:{value:name}}),resume:()=>resume(),feed:()=>nodes.feed.children.map(x=>x.children.at(-1).textContent)}
}
test('重复、过期、跨会话事件不增加游标，允许非连续序号',()=>{
  const c=client(),s=c.socket()
  s.emit(2);s.emit(2);s.emit(1);s.emit(100,'B');s.emit(8)
  assert.deepEqual(c.feed(),['A2','A8'])
  assert.equal(c.nodes.count.textContent,'2 条')
})
test('断线从最近进度游标继续，重放只显示一次',()=>{
  const c=client(),s=c.socket()
  s.emit(12,'A','progress');s.onclose();c.resume()
  assert.equal(c.socket().url.searchParams.get('after'),'12')
  c.socket().emit(12,'A','progress');c.socket().emit(30);c.socket().emit(30)
  assert.deepEqual(c.feed(),['A30'])
  assert.equal(c.nodes.tasks.children.length,0)
})
test('切换时重置游标，旧连接不串话，恢复原草稿',()=>{
  const c=client(),s=c.socket()
  s.emit(9);c.nodes.text.value='draft';c.switchTo('B')
  assert.equal(c.socket().url.searchParams.get('after'),'0')
  assert.equal(c.socket().url.searchParams.get('session'),'B')
  s.emit(19,'B');c.socket().emit(3,'B')
  assert.deepEqual(c.feed(),['B3'])
  c.switchTo('A');s.emit(25);c.socket().emit(9)
  assert.deepEqual(c.feed(),['A9'])
  assert.equal(c.nodes.text.value,'draft')
})
test('第二个客户端从头回放后与首端一致',()=>{
  const a=client(),b=client('B')
  a.socket().emit(3);a.socket().emit(21)
  b.switchTo('A');assert.equal(b.socket().url.searchParams.get('after'),'0')
  for(const seq of [3,21,21]) b.socket().emit(seq)
  assert.deepEqual(a.feed(),b.feed())
})
test('A 提交后丢失回执，B 成功提问不应清除 A 的重试编号',async()=>{
  const requests=[]
  const c=client('A',async(_url,init)=>{
    requests.push(JSON.parse(init.body))
    if(requests.length===1)throw new Error('response lost')
    return {ok:true}
  })
  c.nodes.text.value='A 的问题'
  await c.nodes.ask.onclick()
  c.switchTo('B');c.nodes.text.value='B 的问题'
  await c.nodes.ask.onclick()
  c.switchTo('A')
  assert.match(c.nodes.err.textContent,/提交状态未确认/)
  await c.nodes.ask.onclick()
  assert.deepEqual(requests[2],requests[0])
  c.nodes.text.value='A 的问题'
  await c.nodes.ask.onclick()
  assert.notEqual(requests[3].request_id,requests[0].request_id)
})
test('切换到 B 后，A 的迟到错误不会出现在 B 的界面',async()=>{
  for(const failed of [true,false]){
    let finish
    const c=client('A',()=>new Promise((resolve,reject)=>{
      finish=()=>failed?reject(new Error()):resolve({ok:false,text:async()=>'A error'})
    }))
    c.nodes.text.value='A 的问题'
    const result=c.nodes.ask.onclick()
    c.switchTo('B')
    finish()
    await result
    assert.equal(c.nodes.err.textContent,'')
  }
})

test('手机默认 Main Chat，电脑按标题选回旧主会话，已选会话保持不变',()=>{
  const mobile=client(null,null,{mobile:true})
  assert.equal(mobile.socket().url.searchParams.get('session'),'主会话')
  const desktop=client(null)
  assert.match(desktop.nodes.title.textContent,/^新会话/)
  const option=desktop.nodes.sessions.children.find(o=>o.text==='Main Chat · 主会话')
  desktop.switchTo(option.value)
  assert.equal(desktop.socket().url.searchParams.get('session'),'主会话')
  assert.equal(client('手动选择',null,{mobile:true}).nodes.title.textContent,'手动选择')
})

// Optional live test: node checks/m4.mjs --binary runtime/Agent-OS-Runtime/target/debug/agent-os-runtime
// Two independent page contexts with a minimal DOM, real loopback HTTP + WebSocket.
if(process.argv[2]==='--binary')test('真实 Host 接续，回放与重新打开均只显示一个结果，两端同步追问', {timeout:15000},async t=>{
  const {spawn}=await import('node:child_process')
  const {mkdtempSync,rmSync}=await import('node:fs')
  const {tmpdir}=await import('node:os')
  const {once}=await import('node:events')
  const {randomUUID}=await import('node:crypto')
  const {setTimeout:delay}=await import('node:timers/promises')
  const tmp=mkdtempSync(resolve(tmpdir(),'agent-os-m4-'))
  const host=spawn(resolve(process.argv[3]),[],{cwd:tmp,env:{PORT:'0',AGENT_OS_DB:resolve(tmp,'m4.db'),DEMO_MS:'900'},stdio:['ignore','pipe','inherit']})
  const sockets=[]
  t.after(async()=>{
    for(const s of sockets)s.close()
    if(host.pid&&host.exitCode===null&&host.signalCode===null){
      const stopped=once(host,'close')
      host.kill()
      await stopped
    }
    rmSync(tmp,{force:true,recursive:true})
  })
  const [banner]=await once(host.stdout,'data',{signal:AbortSignal.timeout(5000)})
  const href=banner.toString().match(/http:\/\/127\.0\.0\.1:\d+/)?.[0]
  assert.ok(href)
  const page=await (await fetch(href)).text()
  assert.equal(page.match(/<script>([\s\S]*?)<\/script>/)[1],script,'build the latest embedded web page first')
  const request=(path,init)=>fetch(new URL(path,href),{...init,headers:{...init?.headers,Origin:href}})
  class Socket extends WebSocket {
    constructor(url){super(url);sockets.push(this)}
  }
  const connect=mobile=>client(null,request,{href,mobile,Socket,uuid:randomUUID})
  const until=async(test,label)=>{
    const deadline=Date.now()+4000
    while(!test()){
      assert.ok(Date.now()<deadline,label)
      await delay(10)
    }
  }
  const mobile=connect(true), desktop=connect(false)
  const note='待办：核对会话', result='已整理 1 条待办\n1. 核对会话'
  mobile.nodes.text.value=note
  await mobile.nodes.compose.onsubmit({preventDefault(){}})
  await until(()=>mobile.feed().includes(note),'missing submitted message')
  assert.deepEqual(desktop.feed(),[])
  const title=desktop.nodes.sessions.children.find(o=>o.text===mobile.nodes.title.textContent)
  assert.equal(title.value,'主会话')
  desktop.switchTo(title.value)
  await until(()=>desktop.feed().includes(result)&&mobile.feed().includes(result),'missing delivery')
  assert.deepEqual(desktop.feed(),mobile.feed())
  assert.equal(desktop.feed().filter(x=>x===result).length,1)
  desktop.switchTo('另一个会话')
  desktop.switchTo(title.value)
  await until(()=>desktop.feed().includes(result),'missing replay')
  desktop.nodes.text.value='ping'
  await desktop.nodes.ask.onclick()
  await until(()=>desktop.feed().includes('pong')&&mobile.feed().includes('pong'),'missing follow-up')
  assert.deepEqual(desktop.feed(),mobile.feed())
  assert.equal(desktop.feed().filter(x=>x===result).length,1)
  const events=await (await request('/api/events?'+new URLSearchParams({session:title.value}))).json()
  assert.equal(events.filter(e=>e.stage==='delivered'&&e.text===result).length,1)
  assert.equal(events.filter(e=>e.stage==='answer'&&e.text==='pong').length,1)
})
