import importlib.util,json,subprocess,sys,threading,time,unittest
from pathlib import Path
GUEST=Path(__file__).resolve().parents[1]/'guest'
spec=importlib.util.spec_from_file_location('agora_containers',Path(__file__).resolve().parents[1]/'guest/containers.py')
containers=importlib.util.module_from_spec(spec);spec.loader.exec_module(containers)

def done(result,code=0,stdout='',stderr=''):return subprocess.CompletedProcess(result,code,stdout,stderr)

class FakeService(containers.ContainerService):
 """Emulates the Podman CLI calls the service makes, recording each one."""
 def __init__(self):
  super().__init__(engine='podman',limits={'vcpus':2,'workerMemoryMiB':1536,'pids':128})
  self.calls=[];self.present={};self.boxes={};self.pull_code=0
 def run(self,*args,timeout=30):
  self.calls.append(args);command=args[0]
  if command=='images':return done(args,stdout=json.dumps([{'Id':v,'Names':[k],'Size':10,'Created':1} for k,v in self.present.items()]))
  if args[:2]==('image','inspect'):
   ref=args[-1];return done(args,stdout=json.dumps([{'Id':self.present[ref],'Size':10}])) if ref in self.present else done(args,1,stderr='no such image')
  if command=='ps':return done(args,stdout=json.dumps([{'State':b['state'],'ExitCode':0,'Image':b['image'],'ImageID':'x','Labels':{containers.OBJECT_LABEL:k,containers.CONFIG_LABEL:b['config'],containers.IMAGE_LABEL:b['image']}} for k,b in self.boxes.items()]))
  if command=='create':
   name=args[args.index('--name')+1];label=next(a for a in args if a.startswith(containers.CONFIG_LABEL+'='))
   self.boxes[name[len(containers.NAME_PREFIX):]]={'state':'created','config':label.split('=',1)[1],'image':args[-1] if '/bin/sh' not in args else args[args.index('/bin/sh')-1]};return done(args)
  if command=='start':self.boxes[args[1][len(containers.NAME_PREFIX):]]['state']='running';return done(args)
  if command=='rm':self.boxes.pop(args[-1][len(containers.NAME_PREFIX):],None);return done(args)
  if command=='stop':self.boxes[args[-1][len(containers.NAME_PREFIX):]]['state']='exited';return done(args)
  if command=='logs':return done(args,stdout='hello\n')
  if command=='exec':return done(args,stdout='ok\n')
  return done(args)
 def stream(self,job,args,timeout):
  self.calls.append(tuple(args))
  if args[0]=='pull':
   if not self.pull_code:self.present[args[1]]='sha256:pulled'
   job.append('Trying to pull\n' if not self.pull_code else 'Error: denied\n');return self.pull_code
  if args[0]=='build':self.present[args[args.index('-t')+1]]='sha256:built';return 0
  return 1

class FakeFabric:
 """Records network requests; containers in `attached` join switches."""
 def __init__(self):self.applied=[];self.attached_ids=set();self.missing=False
 def apply(self,topology,basis=None):
  if self.missing:raise containers.fabric.NetworkMissing()
  topo=containers.fabric.topology(topology);self.applied.append((topo,basis))
  self.attached_ids={link['node'] for link in topo['links']};return {'hash':'h','applied':True}
 def attached(self,identifier):return identifier in self.attached_ids
 def netns_path(self,identifier):return '/run/netns/agc-'+identifier
 def ready(self,identifier):return True
 def hosts_path(self,identifier):return Path('/var/lib/agora-containers/hosts')/identifier
 def summary(self):return {'hash':'h','switches':{}}
 def details(self,identifier):return {'object':identifier,'present':True}
 def restore(self):pass

def wait(service,kind,key):
 for _ in range(200):
  job=service._job(kind,key)
  if job and not job.active:return job
  time.sleep(.01)
 raise AssertionError('job did not finish')

class ReferenceTests(unittest.TestCase):
 def test_short_names_resolve_like_docker(self):
  n=containers.normalize_reference
  self.assertEqual(n('python'),'docker.io/library/python:latest')
  self.assertEqual(n(' python:3.12-slim '),'docker.io/library/python:3.12-slim')
  self.assertEqual(n('bitnami/redis:7'),'docker.io/bitnami/redis:7')
  self.assertEqual(n('ghcr.io/owner/app:v1'),'ghcr.io/owner/app:v1')
  self.assertEqual(n('registry:5000/app'),'registry:5000/app:latest')
  self.assertEqual(n('index.docker.io/library/alpine:3'),'docker.io/library/alpine:3')
  digest='sha256:'+'a'*64
  self.assertEqual(n('alpine@'+digest),'docker.io/library/alpine@'+digest)
  for bad in ('', 'Python', 'a b', '../x', 'alpine:', 'x'*256, '--privileged', 'alpine;rm', None):
   with self.assertRaises(ValueError):n(bad)
 def test_dockerfile_images_are_content_addressed(self):
  a=containers.image_spec({'source':'dockerfile','dockerfile':'FROM alpine\nRUN true\n'})
  b=containers.image_spec({'source':'dockerfile','dockerfile':'FROM alpine\nRUN false\n'})
  self.assertTrue(a['reference'].startswith('localhost/agora-dockerfile:'));self.assertNotEqual(a['reference'],b['reference'])
  self.assertEqual(containers.normalize_reference(a['reference']),a['reference'])
  for bad in ({'source':'dockerfile','dockerfile':'RUN true'},{'source':'dockerfile','dockerfile':'FROM x\n'+'#'*70000},{'source':'other'},{'source':'registry','reference':'alpine','extra':1},{'source':'registry','reference':a['reference']}):
   with self.assertRaises(ValueError):containers.image_spec(bad)
 def test_environment_and_commands_are_bounded(self):
  self.assertEqual(containers.environment(['A=1','B_2=x=y']),['A=1','B_2=x=y'])
  for bad in (['1A=x'],['A'],['A=1','A=2'],['A=\n'],['K%d=v'%i for i in range(33)],'A=1'):
   with self.assertRaises(ValueError):containers.environment(bad)
  with self.assertRaises(ValueError):containers.container_command('x'*4097)

class ServiceTests(unittest.TestCase):
 def test_requests_reject_unknown_operations_and_fields(self):
  service=FakeService()
  for request in ({'operation':'run'},{'operation':'stop','container':'a','privileged':True},{'operation':'stop','container':'../a'},[]):
   self.assertEqual(service.respond(request)['error'],'CONTAINER_REQUEST_INVALID')
  self.assertEqual(service.calls,[])
 def test_start_builds_an_isolated_container_from_the_connected_image(self):
  service=FakeService()
  result=service.handle({'operation':'start','container':'box-1','image':{'source':'registry','reference':'python:3.12'},'command':'sleep 5','env':['MODE=dev']})
  self.assertEqual(result['reference'],'docker.io/library/python:3.12')
  self.assertEqual(wait(service,'container','box-1').status,'done')
  create=next(c for c in service.calls if c[0]=='create')
  for flag in ('--userns=auto:size=65536','--network=host','--cgroup-parent=/agora-containers','--security-opt=no-new-privileges','--memory=768m','--cpus=2','-it'):self.assertIn(flag,create)
  self.assertEqual(create[-4:],('docker.io/library/python:3.12','/bin/sh','-c','sleep 5'))
  self.assertIn(('pull','docker.io/library/python:3.12'),service.calls)
  self.assertEqual(service.boxes['box-1']['state'],'running')
  # Starting a running container with the same image changes nothing.
  service.calls.clear();service.handle({'operation':'start','container':'box-1','image':{'source':'registry','reference':'python:3.12'},'command':'sleep 5','env':['MODE=dev']});wait(service,'container','box-1')
  self.assertFalse([c for c in service.calls if c[0] in ('create','rm','pull','start')])
 def test_connecting_another_image_rebuilds_the_environment(self):
  service=FakeService();service.present['docker.io/library/alpine:3']='sha256:a'
  service.handle({'operation':'start','container':'box','image':{'source':'registry','reference':'alpine:3'}});wait(service,'container','box')
  service.handle({'operation':'stop','container':'box'})
  service.calls.clear()
  service.handle({'operation':'start','container':'box','image':{'source':'dockerfile','dockerfile':'FROM alpine:3\nRUN echo hi\n'}});job=wait(service,'container','box')
  self.assertEqual(job.status,'done')
  names=[c[0] for c in service.calls];self.assertLess(names.index('build'),names.index('rm'));self.assertLess(names.index('rm'),names.index('create'))
  build=next(c for c in service.calls if c[0]=='build');self.assertIn('--userns=auto:size=65536',build);self.assertIn('--network=host',build)
  self.assertTrue(service.boxes['box']['image'].startswith('localhost/agora-dockerfile:'))
 def test_failed_pull_is_reported_on_the_container(self):
  service=FakeService();service.pull_code=1
  service.handle({'operation':'start','container':'box','image':{'source':'registry','reference':'missing/image'}})
  job=wait(service,'container','box');self.assertEqual(job.status,'error');self.assertIn('Error: denied',job.error)
  state=service.handle({'operation':'status','containers':['box'],'images':['missing/image']})
  self.assertEqual(state['containers']['box']['status'],'missing');self.assertEqual(state['containers']['box']['job']['status'],'error')
  self.assertEqual(state['images']['missing/image'],{'status':'missing','reference':'docker.io/missing/image:latest'})
  self.assertNotIn('create',[c[0] for c in service.calls])
 def test_activity_counts_live_containers_and_unfinished_jobs(self):
  service=FakeService();service.boxes={key:{'state':state,'config':'','image':'x'} for key,state in (('a','running'),('b','exited'),('c','paused'))}
  self.assertEqual(service.handle({'operation':'activity'}),{'running':2,'jobs':0})
  service.jobs[('image','x')]=containers.Job('image','x')
  self.assertEqual(service.handle({'operation':'activity'})['jobs'],1)
  with self.assertRaises(ValueError):service.handle({'operation':'activity','containers':[]})
 def test_status_exec_logs_and_removal(self):
  service=FakeService();service.present['docker.io/library/alpine:latest']='sha256:a'
  with self.assertRaises(ValueError):service.handle({'operation':'exec','container':'box','command':'id'})
  service.handle({'operation':'start','container':'box','image':{'source':'registry','reference':'alpine'}});wait(service,'container','box')
  state=service.handle({'operation':'status','containers':['box','other'],'images':['alpine']})
  self.assertEqual(state['containers']['box']['status'],'running');self.assertNotIn('config',state['containers']['box'])
  self.assertEqual(state['containers']['other']['status'],'missing');self.assertEqual(state['images']['alpine']['status'],'ready')
  self.assertEqual(service.handle({'operation':'exec','container':'box','command':'id'})['output'],'ok\n')
  self.assertEqual(service.handle({'operation':'logs','container':'box','tail':10})['output'],'hello\n')
  with self.assertRaises(ValueError):service.handle({'operation':'logs','container':'box','tail':501})
  self.assertTrue(service.handle({'operation':'remove','container':'box'})['removed']);self.assertNotIn('box',service.boxes)
 def test_image_prepare_reuses_present_images_and_removal_reports_use(self):
  service=FakeService();service.present['docker.io/library/alpine:latest']='sha256:a'
  self.assertEqual(service.handle({'operation':'image_prepare','image':{'source':'registry','reference':'alpine'}})['status'],'ready')
  self.assertNotIn('pull',[c[0] for c in service.calls])
  original=service.run
  def busy(*args,timeout=30):return done(args,1,stderr='Error: image used by abc: image is in use by a container') if args[0]=='rmi' else original(*args,timeout=timeout)
  service.run=busy
  self.assertIn('컨테이너',service.respond({'operation':'image_remove','image':{'source':'registry','reference':'alpine'}})['message'])


class LifecycleTests(unittest.TestCase):
 """Jobs that overlap: what was asked last is what the container ends up as."""
 IMAGE={'source':'registry','reference':'alpine'};REF='docker.io/library/alpine:latest'
 def start(self,service,key='box'):return service.handle({'operation':'start','container':key,'image':self.IMAGE})
 def slow(self,service,at):
  """The engine call `at` waits for `go`; `there` says that it was reached."""
  there,go,original=threading.Event(),threading.Event(),service.run
  def run(*args,timeout=30):
   if args[0]==at and not go.is_set():there.set();go.wait(5)
   return original(*args,timeout=timeout)
  service.run=run;return there,go
 def test_a_stop_during_a_start_wins(self):
  for operation in ('stop','remove'):
   for at in ('create','start'):
    service=FakeService();service.present[self.REF]='sha256:a';there,go=self.slow(service,at)
    self.start(service);self.assertTrue(there.wait(5))
    threading.Timer(.1,go.set).start()
    service.handle({'operation':operation,'container':'box'})
    self.assertNotEqual(service.boxes.get('box',{}).get('state'),'running',(operation,at))
    if operation=='remove':self.assertNotIn('box',service.boxes)
 def test_a_start_right_after_a_stop_is_not_lost(self):
  service=FakeService();service.present[self.REF]='sha256:a';there,go=self.slow(service,'create')
  self.start(service);self.assertTrue(there.wait(5));service._cancel('container','box')
  threading.Timer(.1,go.set).start()
  self.start(service);self.assertEqual(wait(service,'container','box').status,'done')
  self.assertEqual(service.boxes['box']['state'],'running')
 def test_a_waiting_job_can_be_cancelled(self):
  service=FakeService();lock=service._image_lock(self.REF);lock.acquire()
  self.start(service);time.sleep(.05);before=time.time()
  service.handle({'operation':'stop','container':'box'});self.assertLess(time.time()-before,2)
  self.assertNotIn('create',[c[0] for c in service.calls]);lock.release()
 def test_a_stop_clears_an_old_failure(self):
  service=FakeService();service.pull_code=1;self.start(service);self.assertEqual(wait(service,'container','box').status,'error')
  service.handle({'operation':'stop','container':'box'})
  self.assertEqual(service.handle({'operation':'status','containers':['box']})['containers']['box'],{'status':'missing'})
 def test_an_image_object_shows_the_pull_of_a_container(self):
  service=FakeService();there,go,original=threading.Event(),threading.Event(),service.stream
  def stream(*args):there.set();go.wait(5);return original(*args)
  service.stream=stream;self.start(service);self.assertTrue(there.wait(5))
  self.assertEqual(service.handle({'operation':'status','images':['alpine']})['images']['alpine']['job']['status'],'pulling')
  go.set();wait(service,'container','box')
  self.assertNotIn('job',service.handle({'operation':'status','images':['alpine']})['images']['alpine'])
 def test_one_bad_image_name_does_not_hide_the_rest(self):
  service=FakeService();service.present[self.REF]='sha256:a'
  images=service.handle({'operation':'status','images':['alpine','Bad Name']})['images']
  self.assertEqual(images['alpine']['status'],'ready');self.assertEqual(images['Bad Name']['job']['status'],'error')
 def test_prune_stops_only_the_named_containers(self):
  service=FakeService();service.boxes={key:{'state':state,'config':'','image':'x'} for key,state in (('kept','running'),('gone','running'),('old','exited'))}
  service.run=lambda *args,timeout=30,run=service.run:([service.boxes[a[len(containers.NAME_PREFIX):]].update(state='exited') for a in args[3:]],done(args))[1] if args[0]=='stop' else run(*args,timeout=timeout)
  self.assertEqual(service.handle({'operation':'status','containers':['kept']})['unlisted'],['gone'])
  self.assertEqual(service.handle({'operation':'prune','containers':['gone','old','never']}),{'stopped':['gone']})
  self.assertNotIn('unlisted',service.handle({'operation':'status','containers':['kept']}))
  self.assertEqual({k:b['state'] for k,b in service.boxes.items()},{'kept':'running','gone':'exited','old':'exited'})
  for bad in (None,'kept',['../x'],['a']*(containers.MAX_IDS+1)):
   self.assertEqual(service.respond({'operation':'prune','containers':bad})['error'],'CONTAINER_REQUEST_INVALID')

class EngineTests(unittest.TestCase):
 def create(self,command,entrypoint):
  return FakeService().create_args('box','img','c',command,[],'host',entrypoint)
 def test_commands_respect_the_image_entrypoint(self):
  script=['docker-entrypoint.sh']
  self.assertEqual(self.create('postgres -c "a b=1"',script)[-4:],['img','postgres','-c','a b=1'])
  for shell in ('cd /x && run','echo $HOME','A=1 run','exec run'):self.assertEqual(self.create(shell,script)[-4:],['img','/bin/sh','-c',shell])
  # A program as entrypoint would take the shell for its own arguments.
  self.assertEqual(self.create('git --version',['git'])[-5:],['--entrypoint','/bin/sh','img','-c','git --version'])
  self.assertEqual(self.create('run',[])[-4:],['img','/bin/sh','-c','run'])
  self.assertEqual(self.create('',['git'])[-1],'img')
 def test_errors_name_their_reason(self):
  self.assertEqual(containers._reason('Error: denied\ntime="x" level=error msg="y"\n'),'Error: denied')
  self.assertEqual(containers._reason('Error: write /x: no space left on device'),containers.DISK_FULL)
 def test_a_nearly_full_disk_stops_a_pull_before_the_engine_breaks(self):
  service=containers.ContainerService(engine='sleep',limits={'vcpus':1,'workerMemoryMiB':256,'pids':64})
  original=containers.disk_low;self.addCleanup(setattr,containers,'disk_low',original)
  containers.disk_low=lambda:True
  with self.assertRaisesRegex(containers.JobFailed,'디스크'):service.stream(containers.Job('image','x'),['30'],60)
 def test_tools_outside_bin_are_found_without_a_path(self):
  code=f"import importlib.util as u;s=u.spec_from_file_location('c',{str(GUEST/'containers.py')!r});m=u.module_from_spec(s);s.loader.exec_module(m);import os;print(os.environ['PATH'])"
  found=subprocess.run([sys.executable,'-c',code],env={},capture_output=True,text=True)
  self.assertIn('/usr/sbin',found.stdout.split(':'),found.stderr)


class BuildTests(unittest.TestCase):
 """Dockerfiles with files: what code objects of the canvas are built from."""
 SPEC={'source':'dockerfile','dockerfile':'FROM debian\nCOPY app/ ./\n','files':{'app/main.py':'print("한글")\n','app/분석.py':'x=1\n'},'owner':'frame'}
 def test_a_build_is_named_after_its_files_too(self):
  spec=containers.image_spec(self.SPEC)
  # The same build in tests/frameBuild.test.js of the web app.
  self.assertEqual(spec['reference'],'localhost/agora-dockerfile:16e368b21ec58660b8e0939688a964c6f34ccccb')
  changed=containers.image_spec({**self.SPEC,'files':{**self.SPEC['files'],'app/main.py':'print(1)\n'}})
  self.assertNotEqual(spec['reference'],changed['reference'])
  plain={'source':'dockerfile','dockerfile':self.SPEC['dockerfile']}
  self.assertEqual(containers.image_spec({**plain,'files':{},'owner':'a'})['reference'],containers.image_spec(plain)['reference'])
 def test_files_stay_in_the_build_folder(self):
  for path in ('../x','/etc/passwd','a/../b','a//b','./a','a\\b','a\nb','Dockerfile','','a/','😀'):
   with self.assertRaises(ValueError,msg=path):containers.image_spec({**self.SPEC,'files':{path:'x'}})
  for files in ({'a':1},{'a':'x','a/b':'y'},{'a':'x'*(400*1024)},{f'f{n}':'' for n in range(81)},['a']):
   with self.assertRaises(ValueError):containers.image_spec({**self.SPEC,'files':files})
  for bad in ({'requires':[{'dockerfile':'RUN true'}]},{'requires':[{'dockerfile':'FROM x','owner':'a'}]},{'requires':[{'dockerfile':'FROM x'}]*5},{'owner':'../a'}):
   with self.assertRaises(ValueError):containers.image_spec({**self.SPEC,**bad})
  with self.assertRaises(ValueError):containers.image_spec({'source':'registry','reference':'alpine','files':{}})
 def test_stages_are_built_once_and_earlier_builds_are_replaced(self):
  service=FakeService();stage={'dockerfile':'FROM debian\nRUN apt-get install gcc\n'};request={**self.SPEC,'requires':[stage]}
  stage_name=containers.image_spec({**stage,'source':'dockerfile'})['reference'];built=[]
  original=service.run
  def run(*args,timeout=30):
   if args[0]=='images' and '--filter' in args:service.calls.append(args);return done(args,stdout='\n'.join(service.present))
   if args[0]=='rmi':service.calls.append(args);service.present.pop(args[1]);return done(args)
   return original(*args,timeout=timeout)
  def stream(job,args,timeout):
   folder=Path(args[-1]);built.append({str(f.relative_to(folder)):f.read_text() for f in folder.rglob('*') if f.is_file()})
   self.assertIn(containers.OWNER_LABEL+'=frame',args);return FakeService.stream(service,job,args,timeout)
  service.run,service.stream=run,stream
  first=service.handle({'operation':'image_prepare','image':request})['reference'];wait(service,'image',first)
  self.assertEqual(built,[{},self.SPEC['files']]);self.assertEqual(set(service.present),{stage_name,first})
  second=service.handle({'operation':'image_prepare','image':{**request,'files':{'app/main.py':'print(2)'}}})['reference'];wait(service,'image',second)
  self.assertEqual(len(built),3);self.assertEqual(set(service.present),{stage_name,second})
  service.handle({'operation':'image_remove','image':{**request,'files':{'app/main.py':'print(2)'}}});self.assertEqual(service.present,{})
 def test_a_failed_build_says_what_the_compiler_said(self):
  log='[1/2] STEP 3/3: RUN gcc x.c\nx.c:1:14: error: unknown type name\n    1 | int main(){ retrun 0; }\nError: building at STEP "RUN gcc x.c": while running runtime: exit status 1\n'
  self.assertEqual(containers._build_reason(log),'x.c:1:14: error: unknown type name\n    1 | int main(){ retrun 0; }')
  self.assertEqual(containers._build_reason('STEP 1/2: FROM nope\nError: creating build container: denied\n'),'Error: creating build container: denied')
  self.assertEqual(containers._build_reason('STEP 2/2: RUN x\ncc: No space left on device\nno space left on device\n'),containers.DISK_FULL)

class NetworkServiceTests(unittest.TestCase):
 def service(self):
  service=FakeService();service.fabric=FakeFabric();return service
 def test_a_container_on_a_switch_joins_its_own_namespace_and_names(self):
  service=self.service()
  topology={'switches':[{'id':'sw'}],'containers':[{'id':'box','name':'web'}],'links':[{'node':'box','switch':'sw'}]}
  service.handle({'operation':'start','container':'box','image':{'source':'registry','reference':'alpine'},'topology':topology,'basis':4})
  self.assertEqual(wait(service,'container','box').status,'done')
  self.assertEqual(service.fabric.applied[0][1],4)
  create=next(c for c in service.calls if c[0]=='create')
  self.assertIn('--network=ns:/run/netns/agc-box',create);self.assertNotIn('--network=host',create)
  self.assertIn('/var/lib/agora-containers/hosts/box:/etc/hosts:ro',create);self.assertIn(f'{containers.NETWORK_LABEL}=isolated',create)
 def test_joining_or_leaving_switches_recreates_the_container_on_its_next_start(self):
  service=self.service();image={'source':'registry','reference':'alpine'}
  service.handle({'operation':'start','container':'box','image':image});wait(service,'container','box')
  first=service.boxes['box']['config']
  self.assertIn('--network=host',next(c for c in service.calls if c[0]=='create'))
  service.handle({'operation':'start','container':'box','image':image,'topology':{'switches':[{'id':'sw'}],'containers':[{'id':'box'}],'links':[{'node':'box','switch':'sw'}]}})
  wait(service,'container','box');self.assertNotEqual(service.boxes['box']['config'],first)
 def test_network_operations_are_validated_and_reported(self):
  service=self.service()
  self.assertEqual(service.handle({'operation':'network_apply','topology':{},'basis':1})['hash'],'h')
  self.assertEqual(service.handle({'operation':'network_status','object':'sw'})['present'],True)
  self.assertEqual(service.handle({'operation':'status','containers':[],'images':[],'network':True})['network']['hash'],'h')
  for bad in ({'operation':'network_apply','topology':{'switches':[{'id':'../x'}]}},{'operation':'network_status','object':'a b'},
              {'operation':'start','container':'box','image':{'source':'registry','reference':'alpine'},'topology':{'hosts':1}},
              {'operation':'start','container':'box','image':{'source':'registry','reference':'alpine'},'basis':-1}):
   self.assertEqual(service.respond(bad)['error'],'CONTAINER_REQUEST_INVALID',bad)
  service.fabric.missing=True
  self.assertEqual(service.respond({'operation':'network_apply','topology':{}})['error'],'CONTAINER_NETWORK_MISSING')

if __name__=='__main__':unittest.main()