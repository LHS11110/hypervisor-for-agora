import copy,importlib.util,ipaddress,tempfile,types,unittest
from unittest import mock
from pathlib import Path
spec=importlib.util.spec_from_file_location('agora_fabric',Path(__file__).resolve().parents[1]/'guest/fabric.py')
fabric=importlib.util.module_from_spec(spec);spec.loader.exec_module(fabric)

def drawn(**extra):
 """Two switches joined by r1; r2 gives switch B Internet access; a balancer on A serves c2 and c3."""
 topo={
  'switches':[{'id':'swA','name':'front'},{'id':'swB','name':'back','cidr':'192.168.50.0/24'}],
  'routers':[{'id':'r1','name':'core','nat':False},{'id':'r2','name':'edge','nat':True}],
  'containers':[{'id':'c1','name':'client'},{'id':'c2','name':'web one'},{'id':'c3','name':'web-two'}],
  'balancers':[{'id':'lb','name':'web','algorithm':'round-robin','health':True,'ports':[{'protocol':'tcp','port':80,'target':8080}],'backends':['c2','c3']}],
  'acls':[{'id':'acl','name':'guard','default':'allow','rules':[{'action':'deny','direction':'in','protocol':'tcp','cidr':None,'ports':[22,22]},{'action':'allow','direction':'both','protocol':'icmp','cidr':'10.0.0.0/8','ports':None}]}],
  'links':[{'node':'c1','switch':'swA','acl':'acl'},{'node':'lb','switch':'swA'},{'node':'r1','switch':'swA'},{'node':'r1','switch':'swB'},
           {'node':'r2','switch':'swB'},{'node':'c2','switch':'swB'},{'node':'c3','switch':'swB'}]}
 topo.update(extra);return fabric.topology(topo)

class ValidationTests(unittest.TestCase):
 def test_dangling_or_malformed_topologies_are_refused(self):
  base=drawn()
  bad=[
   {'switches':[{'id':'a','cidr':'8.8.8.0/24'}]},
   {'switches':[{'id':'a','cidr':'10.0.0.0/8'}]},
   {'switches':[{'id':'a','cidr':'10.89.1.0/24'}]},
   {'switches':[{'id':'a'}],'links':[{'node':'ghost','switch':'a'}]},
   {'switches':[{'id':'a'},{'id':'a'}]},
   {'routers':[{'id':'r','nat':'yes'}]},
   {'containers':[{'id':'c'}],'balancers':[{'id':'b','backends':['missing']}]},
   {'balancers':[{'id':'b','ports':[{'protocol':'tcp','port':80,'target':1},{'protocol':'tcp','port':80,'target':2}]}]},
   {'acls':[{'id':'a','rules':[{'action':'allow','direction':'in','protocol':'icmp','ports':[1,2]}]}]},
   {'acls':[{'id':'a','rules':[{'action':'reject','direction':'in'}]}]},
   {'switches':[{'id':'../x'}]},
   {'switches':[{'id':'a','privileged':True}]},
   {'hosts':[]},
  ]
  for topo in bad:
   with self.assertRaises(ValueError,msg=topo):fabric.topology(topo)
  self.assertEqual(fabric.topology(None)['switches'],[])
  self.assertEqual(base['links'][0],{'node':'c1','switch':'swA','acl':'acl'})

class PlanTests(unittest.TestCase):
 def setUp(self):
  self.plan=fabric.plan(drawn(),{},[ipaddress.ip_network('10.205.0.0/30')])
 def address(self,node,switch):
  return next(l['address'] for l in self.plan['links'] if l['node']==node and l['switch']==switch)
 def test_routers_take_gateway_addresses_and_others_start_at_ten(self):
  self.assertEqual(self.plan['summary']['switches']['swA']['subnet'],'10.88.1.0/24')
  self.assertEqual(self.address('r1','swA'),'10.88.1.1/24')
  self.assertEqual(self.address('r1','swB'),'192.168.50.1/24')
  self.assertEqual(self.address('r2','swB'),'192.168.50.2/24')
  self.assertEqual(self.address('c1','swA'),'10.88.1.10/24')
  self.assertEqual(self.address('lb','swA'),'10.88.1.11/24')
  self.assertEqual(self.address('c2','swB'),'192.168.50.10/24')
 def test_routes_follow_the_drawn_paths_and_the_nat_router_is_the_way_out(self):
  routes=self.plan['routes']
  self.assertEqual(routes[fabric.namespace('container','c1')],[('192.168.50.0/24','10.88.1.1'),('default','10.88.1.1')])
  self.assertEqual(routes[fabric.namespace('container','c2')],[('10.88.1.0/24','192.168.50.1'),('default','192.168.50.2')])
  self.assertEqual(routes[fabric.namespace('router','r1')],[('default','192.168.50.2')])
  self.assertEqual(routes[fabric.namespace('router','r2')],[('10.88.1.0/24','192.168.50.1'),('default','10.89.0.1')])
  self.assertEqual(self.plan['uplinks'][0]['address'],'10.89.0.2/30')
  self.assertTrue(self.plan['namespaces'][fabric.namespace('router','r1')]['forward'])
 def test_a_three_router_chain_is_routed_end_to_end(self):
  topo=fabric.topology({'switches':[{'id':s} for s in 'abcd'],'routers':[{'id':'r1'},{'id':'r2'},{'id':'r3'}],'containers':[{'id':'x'},{'id':'y'}],
   'links':[{'node':'x','switch':'a'},{'node':'r1','switch':'a'},{'node':'r1','switch':'b'},{'node':'r2','switch':'b'},{'node':'r2','switch':'c'},
            {'node':'r3','switch':'c'},{'node':'r3','switch':'d'},{'node':'y','switch':'d'}]})
  planned=fabric.plan(topo)
  subnet={s:planned['summary']['switches'][s]['subnet'] for s in 'abcd'}
  x=dict(planned['routes'][fabric.namespace('container','x')])
  self.assertEqual(set(x),{subnet['b'],subnet['c'],subnet['d']})
  self.assertEqual(set(x.values()),{subnet['a'].replace('0/24','1')})
  r2=dict(planned['routes'][fabric.namespace('router','r2')])
  self.assertEqual(r2[subnet['a']],next(l['address'].split('/')[0] for l in planned['links'] if l['node']=='r1' and l['switch']=='b'))
  self.assertEqual(r2[subnet['d']],next(l['address'].split('/')[0] for l in planned['links'] if l['node']=='r3' and l['switch']=='c'))
  self.assertNotIn('default',x)
 def test_balancer_rules_spread_connections_and_skip_failed_backends(self):
  name=fabric.namespace('balancer','lb')
  info=self.plan['namespaces'][name]
  text=fabric.ruleset(name,info,self.plan)
  self.assertIn('numgen inc mod 2 vmap { 0 : jump lb0_0, 1 : jump lb0_1 }',text)
  self.assertIn('dnat ip to 192.168.50.10:8080',text);self.assertIn('dnat ip to 192.168.50.11:8080',text)
  self.assertIn('ip daddr { 10.88.1.11 } tcp dport 80 jump lb0',text);self.assertIn('ct status dnat masquerade',text)
  healthy=fabric.ruleset(name,info,self.plan,{'c2':False})
  self.assertIn('numgen inc mod 1',healthy);self.assertNotIn('192.168.50.10:8080',healthy)
  self.assertNotIn('lb_pre',fabric.ruleset(name,info,self.plan,{'c2':False,'c3':False}))
  hashed=fabric.plan(drawn(balancers=[{'id':'lb','algorithm':'source-hash','ports':[{'protocol':'udp','port':53,'target':53}],'backends':['c2']}]))
  self.assertIn('jhash ip saddr mod 1',fabric.ruleset(name,hashed['namespaces'][name],hashed))
 def test_acl_rules_are_stateful_and_bound_to_the_port_they_sit_on(self):
  name=fabric.namespace('container','c1')
  text=fabric.ruleset(name,self.plan['namespaces'][name],self.plan)
  iface='n'+fabric.short('swA')
  self.assertIn(f'iifname "{iface}" jump acl0_in',text);self.assertIn(f'oifname "{iface}" jump acl0_out',text)
  self.assertIn('ct direction reply ct state established accept',text);self.assertNotIn('ct state established accept',text.replace('ct direction reply ct state established accept',''))
  self.assertIn('tcp dport 22 counter drop comment "r0"',text)
  self.assertIn('ip saddr 10.0.0.0/8 meta l4proto icmp counter accept comment "r1"',text)
  self.assertIn('ip daddr 10.0.0.0/8 meta l4proto icmp counter accept comment "r1"',text)
  self.assertIn('counter accept comment "default"',text)
  self.assertEqual(fabric.ruleset(fabric.namespace('container','c2'),self.plan['namespaces'][fabric.namespace('container','c2')],self.plan),'')
  self.assertIn('oifname "up0" masquerade',fabric.ruleset(fabric.namespace('router','r2'),self.plan['namespaces'][fabric.namespace('router','r2')],self.plan))
  self.assertIn('ip saddr 10.89.0.0/16 oifname != "u*" masquerade',fabric.root_ruleset(self.plan))
 def test_hosts_name_what_a_container_can_reach(self):
  hosts=self.plan['hosts']['c1']
  self.assertIn('10.88.1.10\tclient c-c1',hosts);self.assertIn('10.88.1.11\tweb',hosts)
  self.assertIn('192.168.50.10\tweb-one c-c2',hosts);self.assertIn('10.88.1.1\tcore',hosts)
 def test_addresses_stay_when_the_drawing_changes(self):
  topo=drawn();topo['containers']=[c for c in topo['containers'] if c['id']!='c2']
  topo['links']=[l for l in topo['links'] if l['node']!='c2'];topo['balancers'][0]['backends']=['c3']
  again=fabric.plan(topo,self.plan['allocations'])
  self.assertEqual(next(l['address'] for l in again['links'] if l['node']=='c3'),self.address('c3','swB'))
  self.assertEqual(again['summary']['switches']['swA']['subnet'],'10.88.1.0/24')
 def test_problems_are_reported_on_the_objects_not_raised(self):
  topo=fabric.topology({'switches':[{'id':'a','cidr':'10.205.0.0/24'},{'id':'b'}],'routers':[{'id':'r','nat':True}],'balancers':[{'id':'lb'}],
                        'acls':[{'id':'loose'}],'containers':[{'id':'c'}],'links':[{'node':'c','switch':'b'}]})
  planned=fabric.plan(topo,{},[ipaddress.ip_network('10.205.0.0/30')])
  self.assertIn('a',planned['issues']);self.assertIn('lb',planned['issues']);self.assertIn('loose',planned['issues']);self.assertIn('r',planned['issues'])
  self.assertNotIn(fabric.namespace('switch','a'),planned['namespaces'])

 def test_equal_paths_take_the_same_router_both_ways(self):
  topo=drawn();topo['routers'].append({'id':'r0','name':'twin','nat':False});topo['links']+=[{'node':'r0','switch':'swA','acl':None},{'node':'r0','switch':'swB','acl':None}]
  planned=fabric.plan(fabric.topology(topo),self.plan['allocations'])
  gateways={link['address'].split('/')[0] for link in planned['links'] if link['node']=='r0'}
  there=dict(planned['routes'][fabric.namespace('container','c1')])['192.168.50.0/24'];back=dict(planned['routes'][fabric.namespace('container','c2')])['10.88.1.0/24']
  self.assertTrue({there,back}<=gateways,(there,back,gateways))

class ApplyTests(unittest.TestCase):
 """What is run when a drawing changes. `ip` and `nft` are recorded; namespaces are a set."""
 def setUp(self):
  folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup);self.folder=Path(folder.name)
  patches=[mock.patch.object(fabric,'NETNS',self.folder/'netns'),mock.patch.object(fabric.Fabric,'namespaces',lambda f:set(self.live)),
           mock.patch.object(fabric.Fabric,'require_tools'),mock.patch.object(fabric.Fabric,'load_modules'),mock.patch.object(fabric.Fabric,'_ensure_checker'),mock.patch.object(Path,'write_text',self.write_text(Path.write_text))]
  for patch in patches:patch.start();self.addCleanup(patch.stop)
  (self.folder/'netns').mkdir();self.live=set();self.busy=set();self.calls=[];self.loaded=[]
  self.fabric=fabric.Fabric(self.folder/'work',self.command)
 @staticmethod
 def write_text(real):return lambda path,*args:None if str(path).startswith('/proc/') else real(path,*args)
 def command(self,args,stdin=None,check=True):
  self.calls.append(args)
  if args[:3]==['ip','netns','add']:self.assertFalse((self.folder/'netns'/args[3]).exists(),'left over from the previous boot');self.live.add(args[3])
  if args[:3]==['ip','netns','del']:self.live.discard(args[3])
  if args[:3]==['ip','netns','exec'] and 'nft' in args and stdin and 'chain' in stdin:self.loaded.append(args[3])
  out='123\n' if args[:3]==['ip','netns','pids'] and args[3] in self.busy else '[]' if '-j' in args else ''
  return types.SimpleNamespace(returncode=0,stdout=out,stderr='')
 def test_a_running_container_keeps_its_namespace_while_unplugged(self):
  c1,c2=fabric.namespace('container','c1'),fabric.namespace('container','c2');topo=drawn();self.fabric.apply(topo);self.busy={c1}
  self.fabric.apply(drawn(links=[link for link in topo['links'] if link['node'] not in('c1','c2')]))
  self.assertIn(c1,self.live);self.assertNotIn(c2,self.live);self.assertFalse(self.fabric.attached('c1'))
  self.calls.clear();self.fabric.apply(topo);self.assertNotIn(['ip','netns','add',c1],self.calls);self.assertIn(['ip','netns','add',c2],self.calls)
 def test_files_of_the_previous_boot_are_not_namespaces(self):
  name=fabric.namespace('container','c1');self.fabric.apply(drawn());self.live.clear();(self.folder/'netns'/name).touch()
  self.fabric.restore();self.assertIn(name,self.live);self.assertTrue(self.fabric.summary()['applied'])
 def test_only_changed_rules_are_loaded_again(self):
  topo=drawn();self.fabric.apply(topo);self.assertIn(fabric.namespace('balancer','lb'),self.loaded);self.loaded.clear()
  topo['switches'][0]['name']='renamed';self.fabric.apply(topo);self.assertNotIn(fabric.namespace('balancer','lb'),self.loaded)
  topo['balancers'][0]['algorithm']='random';self.fabric.apply(topo);self.assertIn(fabric.namespace('balancer','lb'),self.loaded);self.assertNotIn(fabric.namespace('container','c1'),self.loaded)
 def test_turning_checks_off_brings_failed_backends_back(self):
  topo=drawn();self.fabric.apply(topo);self.fabric.health={'lb':{'c2':False,'c3':True}}
  fewer=copy.deepcopy(topo);fewer['balancers'][0]['backends']=['c3'];self.fabric.apply(fewer);self.assertEqual(self.fabric.health,{'lb':{'c3':True}})
  self.fabric.health={'lb':{'c2':False}};topo['balancers'][0]['health']=False;self.fabric.apply(topo);self.assertEqual(self.fabric.health,{})
  name=fabric.namespace('balancer','lb');self.assertIn('mod 2',self.fabric.rules[name])

if __name__=='__main__':unittest.main()
