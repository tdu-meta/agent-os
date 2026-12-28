// node --test checks/m4.mjs [set AGENT_OS_ROOT to override the runtime location]
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {runInNewContext} from 'node:vm'
import {readFileSync} from 'node:fs'
import {resolve} from 'node:path'
import {fileURLToPath} from 'node:url'
const root = process.env.AGENT_OS_ROOT || fileURLToPath(new URL('../runtime/Agent-OS-Runtime/', import.meta.url))
const script = readFileSync(resolve(root,'web/index.html'),'utf8').match(/<script>([\s\S]*?)<\/script>/)[1]
function client(previous='A',fetch) {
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
  const ctx={URL,URLSearchParams,WebSocket,fetch,AbortSignal,crypto:{randomUUID:()=>String(++nextId)},Option:class{},location:{href:'http://localhost:8787'},window:{addEventListener(){}},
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
