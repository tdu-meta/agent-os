"""One CoS turn. Access token is sent by the owner via hidden stdin only."""
import json, time, sys, urllib.request, urllib.error, re, uuid
from pathlib import Path
URL='https://agent-os-lab.tfang-du.chatgpt.site/api/state'
COS='cos-agent-os'
CONTROL='cos-dispatch-control'
SID=dict(zip(('M1','M2','M3','M4','M5','M6','M7'),('s0','s3','s4','s1','s2','s5','s6')))
DEPS={'M1':[],'M2':['M1'],'M3':['M2'],'M4':['M3'],'M5':['M3'],'M6':['M4','M5'],'M7':['M6']}
def plan(rows):
    accepted=set(); result={}
    for m,sid in SID.items():
        row=rows[sid]
        assert row['type']=='session' and row['title'].startswith('[Milestone] '+m+' '), sid
        missing=[p for p in DEPS[m] if p not in accepted]
        if row['status']=='已暂停': state='paused'
        elif missing: state='prep-only'
        elif row['status']=='已通过':
            if row['checks'] and len(row['checks'])==len(row['done']) and all(row['done']) and row['issue'].strip():
                accepted.add(m); state='accepted'
            else: state='review-evidence'
        else: state='ready'
        result[m]=dict(state=state,waiting_for=missing,status=row['status'],issue=row['issue'],v=row.get('v',0),checks=row['checks'])
    return result
def alarms(old,blockers):
    return {k:v for k,v in blockers.items() if k not in old}
def valid_source(source):
    # Only immutable commits in the owner's private runtime repository.
    return isinstance(source, str) and bool(re.fullmatch(
        r'https://github[.]com/tdu-meta/agent-os/commit/[0-9a-f]{40}', source
    ))
def now():return int(time.time()*1000)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None
def main():
    op=sys.argv[1]
    token=sys.stdin.readline().strip()
    assert token
    def api(body=None):
        req=urllib.request.Request(URL,headers={'OAI-Sites-Authorization':'Bearer '+token,'Content-Type':'application/json','Cache-Control':'no-cache'},data=json.dumps(body).encode() if body else None)
        with urllib.request.build_opener(NoRedirect).open(req,timeout=40) as r:return json.load(r)
    def read():return {x['id']:x for x in api()}
    a=read()
    def note(id,sid,title,text):
        return dict(type='note',title=title,text=text,status='已记录',sid=sid,id=id,v=0,updated=now(),a='',b='',reason='',machine='Host node',model='待指定',links='',events=[],plan='',checks=[],done=[],started=0,progress=0,issue='')
    control=a.get(CONTROL,note(CONTROL,COS,'CoS · 调度状态',''))
    state=control.get('dispatch',dict(lease='',until=0,blocked={},source='',sequence=0))
    graph=plan(a)
    def write(row):
        row['updated']=now()
        try: saved=api(row)
        except urllib.error.HTTPError as e:
            if e.code==409:sys.exit('CONFLICT: reread current version, never force a write')
            raise
        row['v']=saved['v']
        return row
    def checkpoint(text):
        control.update(dispatch=state,text=text)
        write(control)
        seen=read()[CONTROL]
        if seen!=control:sys.exit('Unverified control update')
    if op=='status':
        print(json.dumps(dict(graph=graph,control=state,notes=[(r['sid'],r['title'],r['text']) for r in sorted(a.values(),key=lambda x:x['updated'],reverse=True) if r['type']=='note' and r['sid'] in [COS,*SID.values()]][:18]),ensure_ascii=False));return
    if op=='claim':
        if a[COS]['status']=='已暂停' or all(x['state']=='accepted' for x in graph.values()):print('PAUSED_OR_COMPLETE');return
        if state['until']>now():print('BUSY');return
        lease=uuid.uuid4().hex
        state.update(lease=lease,until=now()+55*60000,sequence=state['sequence']+1)
        checkpoint('本轮执行中 · '+str(state['sequence'])+'\n'+state.get('summary',''))
        print(json.dumps(dict(graph=graph,control=state),ensure_ascii=False));return
    assert op in ('renew','assign','finish','accept')
    lease=sys.argv[2]
    assert lease and state['lease']==lease and state['until']>now(),'inactive lease'
    if op=='renew':
        state.update(until=now()+55*60000)
        checkpoint(control['text']);print('RENEWED');return
    payload=json.loads(Path(sys.argv[3]).read_text())
    if op=='accept':
        m=payload['milestone']
        assert graph[m]['state']=='ready'
        row=a[SID[m]]
        assert payload['v']==row['v'] and row['checks']==payload['checks']
        assert payload['proof'] and len(payload['proof'])==len(row['checks']) and all(x.strip() for x in payload['proof'])
        assert payload['environment'].strip() and payload['revision'].strip()
        proof=' · '.join([payload['environment'],payload['revision']])+'\n'+'\n'.join(payload['proof'])
        row.update(done=[True]*len(row['checks']),status='已通过',progress=100,issue=(row['issue']+'\n'+proof).strip())
        write(row)
        assert read()[row['id']]==row
        print('ACCEPTED',m);return
    entries=payload[op]
    if op=='finish':
        assert isinstance(payload['blockers'],dict) and payload['summary'].strip()
        if not valid_source(payload.get('source')):sys.exit('Expected pinned agent-os Git commit URL')
    written=[]
    for m,text in entries.items():
        assert m in SID and text.strip()
        if op=='assign':
            assert graph[m]['state'] not in ('accepted','paused')
            if graph[m]['state']=='prep-only': assert text.startswith('独立准备')
        key=f"cos-{state['sequence']}-{op}-{m.lower()}"
        x=note(key,SID[m],f"[CoS] 第 {state['sequence']} 轮 · "+('派单' if op=='assign' else '回报'),text)
        if key in a:
            assert a[key]['text']==text
        else:write(x)
        written.append(x)
    if written:
        live=read()
        for x in written:assert live[x['id']]['text']==x['text'] and live[x['id']]['sid']==x['sid']
    if op=='finish':
        new=alarms(state['blocked'],payload['blockers'])
        assert read()[CONTROL]['v']==control['v'],'lease changed'
        state.update(lease='',until=0,blocked=payload['blockers'],summary=payload['summary'],source=payload['source'],completed_at=now())
        checkpoint('第 '+str(state['sequence'])+' 轮已结束\n'+state['summary']+'\n当前源码 '+state['source']+'\n待介入 '+('、'.join(state['blocked']) or '无'))
        print(json.dumps({'notify_only':new},ensure_ascii=False))
    print('VERIFIED',len(written))
if __name__=='__main__':main()
