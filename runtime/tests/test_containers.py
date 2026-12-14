import importlib.util,json,subprocess,time,unittest
from pathlib import Path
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