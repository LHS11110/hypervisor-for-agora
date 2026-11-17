"""Notebook-scoped proof cells, using installed proof assistant CLIs."""
import os,re,shutil,subprocess,tempfile,selectors,time,json,html
from pathlib import Path
def lean_goals(binary,source,env,start_line,line_count):
 process=subprocess.Popen([binary,'--server'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env,cwd=str(source.parent))
 buffer=b'';deadline=time.monotonic()+8;states=[]
 def send(value):
  data=json.dumps(value).encode();process.stdin.write(f'Content-Length: {len(data)}\r\n\r\n'.encode()+data);process.stdin.flush()
 def response(identifier):
  nonlocal buffer
  while time.monotonic()<deadline:
   if b'\r\n\r\n' in buffer:
    header,body=buffer.split(b'\r\n\r\n',1);size=int(re.search(rb'Content-Length:\s*(\d+)',header,re.I).group(1))
    if size>2097152:raise ValueError('Proof server message too large')
    if len(body)>=size:
     value=json.loads(body[:size]);buffer=body[size:]
     if value.get('id')==identifier:return value.get('result')
     if 'method' in value and 'id' in value:send({'jsonrpc':'2.0','id':value['id'],'result':None})
     continue
   with selectors.DefaultSelector() as poll:
    poll.register(process.stdout,selectors.EVENT_READ)
    if poll.select(.1):
     chunk=os.read(process.stdout.fileno(),65536)
     if not chunk:raise OSError('Proof server exited')
     buffer+=chunk
  raise TimeoutError('목표 상태 조회 시간 제한')
 try:
  send({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'processId':None,'rootUri':source.parent.as_uri(),'capabilities':{}}});response(1)
  send({'jsonrpc':'2.0','method':'initialized','params':{}})
  text=source.read_text();uri=source.as_uri();lines=text.splitlines()
  send({'jsonrpc':'2.0','method':'textDocument/didOpen','params':{'textDocument':{'uri':uri,'languageId':'lean4','version':1,'text':text}}})
  for n,line in enumerate(lines[start_line:start_line+line_count][:32]):
   if not line.strip():continue
   # Query the tactic's start and end using LSP UTF-16 offsets.
   for char in [len(line)-len(line.lstrip()),len(line.encode('utf-16-le'))//2]:
    identifier=10+len(states)
    send({'jsonrpc':'2.0','id':identifier,'method':'$/lean/plainGoal','params':{'textDocument':{'uri':uri},'position':{'line':start_line+n,'character':char}}})
    result=response(identifier)
    if result is not None:states.append((f'셀 {n+1}행 · 위치 {char}', ('\n\n'.join(result.get('goals',[])) or '활성 목표 없음')[:4000]))
    if sum(len(goal) for _,goal in states)>=12000:return states
  return states
 finally:
  process.kill();process.wait();process.stdin.close();process.stdout.close()

def proof_report(language,body,text,exit_code,states,note=''):
 esc=lambda value:html.escape(str(value))
 body=body[:8000];text=text[:8000]
 bounded=[];remaining=12000
 for label,goal in states:
  if remaining<=0:break
  bounded.append((label,goal[:remaining]));remaining-=len(bounded[-1][1])
 states=bounded
 goals=''.join(f'<details open><summary>{esc(label)}</summary><pre>{esc(goal)}</pre></details>' for label,goal in states)
 if not goals:goals='<p>활성 목표가 조회되지 않았습니다. 정의만 있는 셀이거나 목표 조회를 지원하지 않는 위치일 수 있습니다.</p>'
 status='검사 성공' if exit_code==0 else '검사 실패'
 return f'''<style>body{{font:13px system-ui;margin:0;color:#273246}}header{{padding:10px;background:#eef2f7}}main{{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:10px}}section{{min-width:0;max-height:400px;overflow:auto}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.6 monospace;background:#f6f8fb;padding:8px;border-radius:6px}}summary{{cursor:pointer;font-size:11px}}h3{{font-size:12px}}@media(max-width:420px){{main{{grid-template-columns:1fr}}}}</style><header>{esc(language)} · {status} · 실행 후 수집된 상태</header><main><section><h3>목표 / Goals</h3>{goals}<p>{esc(note)}</p></section><section><h3>증명 소스</h3><pre>{esc(body)}</pre><h3>검사 결과</h3><pre>{esc(text or status)}</pre></section></main>'''

class ProofNotebook:
 def __init__(self):self.documents={};self.counts={}
 def reset(self,key):self.documents.pop(key,None);self.counts.pop(key,None)
 def execute(self,key,code):
  header,_,body=code.partition('\n');parts=header.split();language=parts[0][2:]
  if language not in ('lean4','rocq'):raise ValueError('Unknown proof cell')
  cell=parts[1] if len(parts)>1 else 'default'
  if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',cell):raise ValueError('Invalid proof cell ID')
  command=['/opt/agora/proof/lean/bin/lean'] if language=='lean4' else ['/opt/agora/proof/rocq/bin/rocq','compile']
  binary=command[0]
  if not Path(binary).is_file():
   fallback=shutil.which('lean' if language=='lean4' else 'rocq')
   if not fallback:return {'outputs':[],'exitCode':1,'error':f'{language} 실행 도구가 설치되지 않았습니다. VM 증명 도구 구성을 확인해주세요.'}
   command[0]=fallback
  if key not in self.documents and len(self.documents)>=4:self.reset(next(iter(self.documents)))
  histories=self.documents.setdefault(key,{})
  previous=histories.get(language,{})
  candidate=dict(previous);candidate[cell]=body
  if sum(len(s.encode()) for s in candidate.values())>1048576:raise ValueError('Proof notebook source exceeds 1MiB')
  suffix='.lean' if language=='lean4' else '.v'
  with tempfile.TemporaryDirectory(prefix='agora-proof-') as directory:
   source=Path(directory)/('Notebook'+suffix);source.write_text('\n\n'.join(candidate.values()))
   env={**os.environ,'PATH':'/opt/agora/proof/rocq/bin:'+os.environ.get('PATH',''),'OCAMLLIB':'/opt/agora/proof/rocq/lib/ocaml','OCAMLFIND_CONF':'/opt/agora/proof/rocq/lib/findlib.conf','OCAMLPATH':'/opt/agora/proof/rocq/lib','ROCQLIB':'/opt/agora/proof/rocq/lib/coq'}
   if language=='lean4':env['LD_LIBRARY_PATH']='/opt/agora/proof/lean/lib:/opt/agora/proof/lean/lib/lean'
   with tempfile.TemporaryFile() as output:
    try:
     result=subprocess.run([*command,str(source)],cwd=directory,env=env,stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,timeout=12)
     output.seek(0);text=output.read(65537).decode(errors='replace');truncated=len(text)>65536;text=text[:65536];exit_code=result.returncode
    except subprocess.TimeoutExpired:return {'outputs':[],'exitCode':1,'timedOut':True,'error':'증명 검사 시간 제한(12초)을 초과했습니다.'}
   states=[];note=''
   try:
    if language=='lean4':
     preceding=[]
     for identity,content in candidate.items():
      if identity==cell:break
      preceding.append(content)
     offset=len(('\n\n'.join(preceding)+'\n\n').splitlines()) if preceding else 0
     states=lean_goals(command[0],source,env,offset,len(body.splitlines()))
    else:
     with tempfile.TemporaryFile() as transcript:
      repl=subprocess.run([command[0],'repl'],input=source.read_bytes(),cwd=directory,env=env,stdout=transcript,stderr=subprocess.STDOUT,timeout=8)
      transcript.seek(0);states=[('전술별 목표 변화',transcript.read(49152).decode(errors='replace'))]
   except (OSError,ValueError,TimeoutError,subprocess.TimeoutExpired) as error:note='목표 조회: '+str(error)[:200]
   report=proof_report(language,body,text,exit_code,states,note)
  self.counts[key]=self.counts.get(key,0)+1
  if exit_code==0:histories[language]=candidate
  return {'outputs':[{'output_type':'display_data','data':{'text/html':report,'text/plain':text or ('검사 성공' if exit_code==0 else '검사 실패')},'metadata':{}}],'executionCount':self.counts[key],'exitCode':exit_code,'truncated':truncated}
