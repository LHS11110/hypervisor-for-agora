"""Network functions for canvas containers: switches, routers, load balancers and ACLs.

Everything lives inside the canvas VM, which already is the isolation boundary.
A switch is a Linux bridge in a network namespace of its own; a container,
router or load balancer is a namespace joined to switches by veth pairs. Routes
are computed from the drawn topology (every router learns every subnet it can
reach), a router may give its networks Internet access through NAT, and load
balancers and ACLs are nftables rules in the namespace of the node they belong
to. Only IPv4 is used; IPv6 is switched off in these namespaces so no traffic
bypasses an ACL.

`plan()` is pure (it turns a topology into addresses, routes and rules) and
`Fabric` applies a plan with ip(8) and nft(8), changing only what differs.
"""
import hashlib
import ipaddress
import json
import os
import re
import selectors
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

WORK = Path('/var/lib/agora-containers')
STATE = WORK / 'network.json'
HOSTS = WORK / 'hosts'
MODULES = Path('/runtime-modules/net')
NETNS = Path('/run/netns')
SWITCH_POOL = ipaddress.ip_network('10.88.0.0/16')
UPLINK_POOL = ipaddress.ip_network('10.89.0.0/16')
PRIVATE = [ipaddress.ip_network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10')]
OBJECT_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
MAX_NODES = 128
MAX_LINKS = 256
MAX_RULES = 64
MAX_PORTS = 16
MAX_BACKENDS = 32
HEALTH_INTERVAL = 5
HEALTH_TIMEOUT = 1.0
STALE_WINDOW = 30
ALGORITHMS = ('round-robin', 'random', 'source-hash')
PREFIX = {'switch': 'ags-', 'router': 'agr-', 'balancer': 'agl-', 'container': 'agc-'}


class NetworkMissing(Exception):
    pass


def short(identifier):
    return hashlib.sha1(identifier.encode()).hexdigest()[:8]


def namespace(kind, identifier):
    return PREFIX[kind] + short(identifier)


def label(value, fallback):
    """A hostname label for /etc/hosts."""
    text = re.sub(r'[^a-z0-9-]+', '-', str(value or '').lower()).strip('-')[:63].strip('-')
    return text or fallback


# --- validation -------------------------------------------------------------
def _id(value, what):
    if not isinstance(value, str) or not OBJECT_ID.fullmatch(value):
        raise ValueError(f'{what} 객체를 확인하세요.')
    return value


def _name(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > 80 or '\0' in value:
        raise ValueError('네트워크 객체 이름은 80자 이하여야 합니다.')
    return value.strip()


def _entries(raw, key, limit):
    value = raw.get(key) or []
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError('네트워크 구성이 너무 큽니다.')
    return value


def _fields(entry, allowed, what):
    if not isinstance(entry, dict) or set(entry) - allowed:
        raise ValueError(f'{what} 설정을 확인하세요.')
    return entry


def _cidr(value):
    if value in (None, ''):
        return ''
    try:
        network = ipaddress.ip_network(value, strict=True)
    except (TypeError, ValueError):
        raise ValueError(f'서브넷 형식이 올바르지 않습니다: {str(value)[:40]} (예: 192.168.10.0/24)') from None
    if network.version != 4 or not 16 <= network.prefixlen <= 29 or not any(network.subnet_of(block) for block in PRIVATE):
        raise ValueError('스위치 서브넷은 사설 IPv4 대역의 /16~/29여야 합니다.')
    if network.overlaps(UPLINK_POOL):
        raise ValueError('10.89.0.0/16은 라우터 외부 연결에 쓰입니다. 다른 서브넷을 고르세요.')
    return str(network)


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError('포트는 1~65535여야 합니다.')
    return value


def rule(raw):
    entry = _fields(raw, {'action', 'direction', 'protocol', 'cidr', 'ports'}, 'ACL 규칙')
    action, direction, protocol = entry.get('action'), entry.get('direction'), entry.get('protocol', 'any')
    if action not in ('allow', 'deny') or direction not in ('in', 'out', 'both') or protocol not in ('any', 'tcp', 'udp', 'icmp'):
        raise ValueError('ACL 규칙은 allow|deny, in|out|both, any|tcp|udp|icmp 형식이어야 합니다.')
    cidr = entry.get('cidr')
    if cidr in (None, '', 'any'):
        cidr = None
    else:
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except (TypeError, ValueError):
            raise ValueError(f'ACL 규칙의 주소 범위를 확인하세요: {str(cidr)[:40]}') from None
        if network.version != 4:
            raise ValueError('ACL 규칙에는 IPv4 주소 범위만 쓸 수 있습니다.')
        cidr = str(network)
    ports = entry.get('ports')
    if ports is not None:
        if protocol not in ('tcp', 'udp'):
            raise ValueError('포트는 tcp 또는 udp 규칙에만 지정할 수 있습니다.')
        if not isinstance(ports, list) or len(ports) != 2:
            raise ValueError('ACL 규칙의 포트를 확인하세요.')
        low, high = _port(ports[0]), _port(ports[1])
        if low > high:
            raise ValueError('ACL 규칙의 포트 범위를 확인하세요.')
        ports = [low, high]
    return {'action': action, 'direction': direction, 'protocol': protocol, 'cidr': cidr, 'ports': ports}


def topology(raw):
    """Validates the drawn topology. Unknown fields and dangling references are refused."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or set(raw) - {'switches', 'routers', 'balancers', 'acls', 'containers', 'links'}:
        raise ValueError('네트워크 구성을 확인하세요.')
    seen = set()

    def node(entry, what, allowed):
        entry = _fields(entry, allowed | {'id', 'name'}, what)
        identifier = _id(entry.get('id'), what)
        if identifier in seen:
            raise ValueError('네트워크 객체가 중복되었습니다.')
        seen.add(identifier)
        return identifier, _name(entry.get('name'))

    result = {'switches': [], 'routers': [], 'balancers': [], 'acls': [], 'containers': [], 'links': []}
    for entry in _entries(raw, 'switches', MAX_NODES):
        identifier, name = node(entry, '스위치', {'cidr'})
        result['switches'].append({'id': identifier, 'name': name, 'cidr': _cidr(entry.get('cidr'))})
    for entry in _entries(raw, 'routers', MAX_NODES):
        identifier, name = node(entry, '라우터', {'nat'})
        nat = entry.get('nat', False)
        if type(nat) is not bool:
            raise ValueError('라우터의 NAT 설정을 확인하세요.')
        result['routers'].append({'id': identifier, 'name': name, 'nat': nat})
    for entry in _entries(raw, 'containers', MAX_NODES):
        identifier, name = node(entry, '컨테이너', set())
        result['containers'].append({'id': identifier, 'name': name})
    containers = {entry['id'] for entry in result['containers']}
    for entry in _entries(raw, 'balancers', MAX_NODES):
        identifier, name = node(entry, '로드 밸런서', {'algorithm', 'ports', 'health', 'backends'})
        algorithm = entry.get('algorithm', 'round-robin')
        health = entry.get('health', True)
        if algorithm not in ALGORITHMS or type(health) is not bool:
            raise ValueError('로드 밸런서 설정을 확인하세요.')
        ports, listening = [], set()
        for port in _entries(entry, 'ports', MAX_PORTS):
            port = _fields(port, {'protocol', 'port', 'target'}, '로드 밸런서 포트')
            protocol = port.get('protocol', 'tcp')
            if protocol not in ('tcp', 'udp'):
                raise ValueError('로드 밸런서 포트는 tcp 또는 udp여야 합니다.')
            key = (protocol, _port(port.get('port')))
            if key in listening:
                raise ValueError('로드 밸런서가 같은 포트를 두 번 받습니다.')
            listening.add(key)
            ports.append({'protocol': protocol, 'port': key[1], 'target': _port(port.get('target'))})
        backends = []
        for backend in _entries(entry, 'backends', MAX_BACKENDS):
            backend = _id(backend, '백엔드 컨테이너')
            if backend not in containers:
                raise ValueError('로드 밸런서의 백엔드는 컨테이너여야 합니다.')
            if backend not in backends:
                backends.append(backend)
        result['balancers'].append({'id': identifier, 'name': name, 'algorithm': algorithm, 'health': health, 'ports': ports, 'backends': backends})
    for entry in _entries(raw, 'acls', MAX_NODES):
        identifier, name = node(entry, 'ACL', {'default', 'rules'})
        default = entry.get('default', 'allow')
        if default not in ('allow', 'deny'):
            raise ValueError('ACL 기본 정책은 allow 또는 deny여야 합니다.')
        rules = [rule(value) for value in _entries(entry, 'rules', MAX_RULES)]
        result['acls'].append({'id': identifier, 'name': name, 'default': default, 'rules': rules})
    switches = {entry['id'] for entry in result['switches']}
    endpoints = {entry['id'] for entry in result['routers'] + result['balancers'] + result['containers']}
    acls = {entry['id'] for entry in result['acls']}
    pairs, used = set(), set()
    for entry in _entries(raw, 'links', MAX_LINKS):
        entry = _fields(entry, {'node', 'switch', 'acl'}, '연결')
        node_id, switch_id, acl = entry.get('node'), entry.get('switch'), entry.get('acl')
        if node_id not in endpoints or switch_id not in switches or (acl is not None and acl not in acls):
            raise ValueError('연결된 네트워크 객체를 찾을 수 없습니다.')
        if (node_id, switch_id) in pairs:
            raise ValueError('같은 스위치에 두 번 연결되었습니다.')
        if acl is not None and acl in used:
            raise ValueError('ACL 하나는 연결 하나에만 둘 수 있습니다.')
        pairs.add((node_id, switch_id))
        if acl is not None:
            used.add(acl)
        result['links'].append({'node': node_id, 'switch': switch_id, 'acl': acl})
    for key in ('switches', 'routers', 'balancers', 'acls', 'containers'):
        result[key].sort(key=lambda entry: entry['id'])
    result['links'].sort(key=lambda entry: (entry['node'], entry['switch']))
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


# --- planning ---------------------------------------------------------------
def _assign_subnets(topo, allocations, reserved, issues):
    """Explicit subnets are kept as drawn; the others come from 10.88.0.0/16 and stay stable."""
    subnets, taken = {}, list(reserved)
    previous = allocations.get('subnets', {})
    for switch in topo['switches']:
        if switch['cidr']:
            network = ipaddress.ip_network(switch['cidr'])
            if any(network.overlaps(other) for other in taken):
                issues.setdefault(switch['id'], []).append(f'서브넷 {network}이 다른 네트워크와 겹칩니다.')
                continue
            subnets[switch['id']] = network
            taken.append(network)
    automatic = [switch for switch in topo['switches'] if not switch['cidr']]
    for switch in automatic:
        old = previous.get(switch['id'])
        if old:
            network = ipaddress.ip_network(old)
            if not any(network.overlaps(other) for other in taken):
                subnets[switch['id']] = network
                taken.append(network)
    for switch in automatic:
        if switch['id'] in subnets:
            continue
        for network in SWITCH_POOL.subnets(new_prefix=24):
            if network.network_address.packed[2] == 0 or any(network.overlaps(other) for other in taken):
                continue
            subnets[switch['id']] = network
            taken.append(network)
            break
        else:
            issues.setdefault(switch['id'], []).append('자동으로 줄 서브넷이 남지 않았습니다.')
    return subnets


def _assign_addresses(topo, subnets, allocations, issues):
    """Routers take the low addresses of a subnet (gateways), everything else starts at .10."""
    previous = allocations.get('addresses', {})
    routers = {router['id'] for router in topo['routers']}
    addresses = {}
    by_switch = {}
    for link in topo['links']:
        by_switch.setdefault(link['switch'], []).append(link)
    for switch_id, links in by_switch.items():
        network = subnets.get(switch_id)
        if network is None:
            continue
        hosts = list(network.hosts())
        used = set()
        ordered = sorted(links, key=lambda link: (link['node'] not in routers, link['node']))
        for link in ordered:
            key = f"{switch_id}|{link['node']}"
            old = previous.get(key)
            if old and ipaddress.ip_address(old) in network and old not in used and ipaddress.ip_address(old) in hosts:
                addresses[(link['node'], switch_id)] = ipaddress.ip_address(old)
                used.add(old)
        for link in ordered:
            if (link['node'], switch_id) in addresses:
                continue
            start = 0 if link['node'] in routers else min(9, max(0, len(hosts) - 1))
            candidates = hosts[start:] + hosts[:start]
            for address in candidates:
                if str(address) not in used:
                    addresses[(link['node'], switch_id)] = address
                    used.add(str(address))
                    break
            else:
                issues.setdefault(switch_id, []).append(f'서브넷 {network}에 남은 주소가 없습니다.')
    return addresses


def _assign_uplinks(topo, allocations):
    previous = allocations.get('uplinks', {})
    nat = [router['id'] for router in topo['routers'] if router['nat']]
    uplinks, used = {}, set()
    for router_id in nat:
        index = previous.get(router_id)
        if type(index) is int and 0 <= index < UPLINK_POOL.num_addresses // 4 and index not in used:
            uplinks[router_id] = index
            used.add(index)
    for router_id in nat:
        if router_id in uplinks:
            continue
        index = next(value for value in range(UPLINK_POOL.num_addresses // 4) if value not in used)
        uplinks[router_id] = index
        used.add(index)
    return uplinks


def uplink_addresses(index):
    base = int(UPLINK_POOL.network_address) + index * 4
    return ipaddress.ip_address(base + 1), ipaddress.ip_address(base + 2)


def _routing(topo, subnets, addresses, issues):
    """Static routes for every endpoint, from shortest paths over routers and switches."""
    routers = {router['id']: router for router in topo['routers']}
    attached = {}
    for link in topo['links']:
        if link['switch'] in subnets and (link['node'], link['switch']) in addresses:
            attached.setdefault(link['node'], []).append(link['switch'])
    on_switch = {}
    for node_id, switch_ids in attached.items():
        if node_id in routers:
            for switch_id in switch_ids:
                on_switch.setdefault(switch_id, []).append(node_id)
    for value in on_switch.values():
        value.sort()

    def distances(targets, excluded=None):
        """Hops (routers crossed) from every switch to the nearest target switch."""
        result = {switch_id: 0 for switch_id in targets}
        queue = deque(targets)
        while queue:
            current = queue.popleft()
            for router_id in on_switch.get(current, []):
                if router_id == excluded:
                    continue
                for neighbour in attached.get(router_id, []):
                    if neighbour not in result:
                        result[neighbour] = result[current] + 1
                        queue.append(neighbour)
        return result

    def next_hop(node_id, targets):
        """(gateway, hops) toward the target switches for this endpoint, or None."""
        best = None
        mine = attached.get(node_id, [])
        if any(switch_id in targets for switch_id in mine):
            return None
        table = distances(targets, excluded=node_id)
        for switch_id in sorted(mine):
            for router_id in on_switch.get(switch_id, []):
                if router_id == node_id:
                    continue
                for neighbour in attached.get(router_id, []):
                    hops = table.get(neighbour)
                    if hops is None:
                        continue
                    # Of equally short ways the same router is taken in both directions: an
                    # ACL that saw only half of a connection would drop it.
                    candidate = (hops + 1, router_id, str(addresses[(router_id, switch_id)]))
                    if best is None or candidate < best:
                        best = candidate
        return None if best is None else (best[2], best[0])

    routes, defaults, reach = {}, {}, {}
    nat_switches = {}
    for router_id, router in routers.items():
        if router['nat']:
            for switch_id in attached.get(router_id, []):
                nat_switches.setdefault(switch_id, []).append(router_id)
    for node_id in attached:
        table = []
        for switch_id, network in sorted(subnets.items(), key=lambda pair: str(pair[1])):
            if switch_id in attached[node_id]:
                continue
            hop = next_hop(node_id, {switch_id})
            if hop:
                table.append((str(network), hop[0]))
        routes[node_id] = table
        reach[node_id] = {switch_id for switch_id in subnets if switch_id in attached[node_id]} | {
            switch_id for switch_id, network in subnets.items() if str(network) in {dest for dest, _ in table}}
        if node_id in routers and routers[node_id]['nat']:
            continue  # its default route is its uplink
        nat_here = [router_id for switch_id in attached[node_id] for router_id in nat_switches.get(switch_id, []) if router_id != node_id]
        if nat_here:
            router_id = sorted(nat_here)[0]
            switch_id = next(s for s in sorted(attached[node_id]) if router_id in on_switch.get(s, []))
            defaults[node_id] = str(addresses[(router_id, switch_id)])
            continue
        targets = {switch_id for switch_id in nat_switches}
        hop = next_hop(node_id, targets) if targets else None
        if hop:
            defaults[node_id] = hop[0]
    return attached, routes, defaults, reach


def _distance_table(topo, subnets, addresses, attached):
    routers = {router['id'] for router in topo['routers']}
    on_switch = {}
    for node_id, switch_ids in attached.items():
        if node_id in routers:
            for switch_id in switch_ids:
                on_switch.setdefault(switch_id, set()).add(node_id)

    def hops(source_switches, target_switch):
        seen = {switch_id: 0 for switch_id in source_switches}
        queue = deque(source_switches)
        while queue:
            current = queue.popleft()
            if current == target_switch:
                return seen[current]
            for router_id in on_switch.get(current, ()):
                for neighbour in attached.get(router_id, []):
                    if neighbour not in seen:
                        seen[neighbour] = seen[current] + 1
                        queue.append(neighbour)
        return None
    return hops


def _address_for(node_id, viewer_switches, attached, addresses, hops):
    """The node's address that is the fewest routers away from the viewer."""
    best = None
    for switch_id in sorted(attached.get(node_id, [])):
        distance = hops(viewer_switches, switch_id) if viewer_switches else None
        if distance is None:
            continue
        candidate = (distance, switch_id)
        if best is None or candidate < best:
            best = candidate
    return None if best is None else addresses[(node_id, best[1])]


def plan(topo, allocations=None, reserved=()):
    """Turns a validated topology into namespaces, links, routes, rules and hosts files."""
    allocations = allocations or {}
    issues = {}
    subnets = _assign_subnets(topo, allocations, reserved, issues)
    addresses = _assign_addresses(topo, subnets, allocations, issues)
    uplinks = _assign_uplinks(topo, allocations)
    attached, routes, defaults, reach = _routing(topo, subnets, addresses, issues)
    hops = _distance_table(topo, subnets, addresses, attached)
    kinds = {}
    for kind, key in (('switch', 'switches'), ('router', 'routers'), ('balancer', 'balancers'), ('container', 'containers')):
        for entry in topo[key]:
            kinds[entry['id']] = kind
    names = {entry['id']: entry['name'] for key in ('switches', 'routers', 'balancers', 'acls', 'containers') for entry in topo[key]}
    acls = {entry['id']: entry for entry in topo['acls']}

    namespaces = {}
    for switch in topo['switches']:
        if switch['id'] in subnets:
            namespaces[namespace('switch', switch['id'])] = {'kind': 'switch', 'object': switch['id']}
    links = []
    for link in topo['links']:
        address = addresses.get((link['node'], link['switch']))
        if address is None:
            continue
        kind = kinds[link['node']]
        node_ns = namespace(kind, link['node'])
        namespaces.setdefault(node_ns, {'kind': kind, 'object': link['node']})
        network = subnets[link['switch']]
        links.append({
            'node': link['node'], 'switch': link['switch'], 'acl': link['acl'],
            'ns': node_ns, 'iface': 'n' + short(link['switch']),
            'peer_ns': namespace('switch', link['switch']), 'peer': 'p' + short(link['node']),
            'address': f'{address}/{network.prefixlen}',
        })
    for router in topo['routers']:
        if router['nat'] and router['id'] in attached:
            namespaces.setdefault(namespace('router', router['id']), {'kind': 'router', 'object': router['id']})
    for router_id in [router['id'] for router in topo['routers']]:
        name = namespace('router', router_id)
        if name in namespaces:
            namespaces[name]['forward'] = True
    for balancer in topo['balancers']:
        name = namespace('balancer', balancer['id'])
        if name in namespaces:
            namespaces[name]['forward'] = True
        elif balancer['id'] not in attached:
            issues.setdefault(balancer['id'], []).append('로드 밸런서를 스위치에 연결하세요.')

    uplink_list = []
    for router in topo['routers']:
        if not router['nat']:
            continue
        if router['id'] not in attached:
            issues.setdefault(router['id'], []).append('라우터를 스위치에 연결하세요.')
            continue
        root_address, router_address = uplink_addresses(uplinks[router['id']])
        uplink_list.append({'router': router['id'], 'ns': namespace('router', router['id']), 'iface': 'up0',
                            'root': 'u' + short(router['id']), 'address': f'{router_address}/30',
                            'root_address': f'{root_address}/30', 'gateway': str(root_address)})
    for router in topo['routers']:
        if router['id'] in attached and len(attached[router['id']]) < 2 and not router['nat']:
            issues.setdefault(router['id'], []).append('라우터는 스위치 둘 이상을 연결하거나 외부 연결(NAT)을 켜야 의미가 있습니다.')

    route_table = {}
    for node_id, table in routes.items():
        name = namespace(kinds[node_id], node_id)
        entry = list(table)
        if node_id in defaults:
            entry.append(('default', defaults[node_id]))
        route_table[name] = entry
    for uplink in uplink_list:
        route_table.setdefault(uplink['ns'], []).append(('default', uplink['gateway']))

    # Load balancers: backends are reached through the shortest routed path.
    balancers = {}
    for balancer in topo['balancers']:
        name = namespace('balancer', balancer['id'])
        if name not in namespaces:
            continue
        vips = [str(addresses[(balancer['id'], switch_id)]) for switch_id in sorted(attached.get(balancer['id'], []))]
        members = []
        for backend in balancer['backends']:
            address = _address_for(backend, attached.get(balancer['id'], []), attached, addresses, hops)
            if address is None:
                issues.setdefault(balancer['id'], []).append(f'백엔드 {names.get(backend) or backend}에 닿을 경로가 없습니다.')
                continue
            members.append({'id': backend, 'ip': str(address)})
        if not balancer['ports']:
            issues.setdefault(balancer['id'], []).append('받을 포트를 하나 이상 지정하세요.')
        if not balancer['backends']:
            issues.setdefault(balancer['id'], []).append('컨테이너를 연결해 백엔드로 지정하세요.')
        balancers[name] = {'object': balancer['id'], 'vips': vips, 'algorithm': balancer['algorithm'],
                           'health': balancer['health'], 'ports': balancer['ports'], 'backends': members}

    acl_links = {}
    for link in links:
        if link['acl']:
            acl_links.setdefault(link['ns'], []).append({'iface': link['iface'], 'acl': acls[link['acl']]})
    for acl in topo['acls']:
        if not any(link['acl'] == acl['id'] for link in links):
            issues.setdefault(acl['id'], []).append('ACL을 스위치와 컨테이너·라우터·로드 밸런서 사이에 연결하세요.')

    # /etc/hosts for every attached container: names of everything it can reach.
    hosts = {}
    containers = [entry for entry in topo['containers'] if entry['id'] in attached]
    named = [entry for entry in topo['containers'] + topo['balancers'] + topo['routers'] if entry['id'] in attached]
    for container in containers:
        lines = ['127.0.0.1\tlocalhost', '::1\tlocalhost ip6-localhost ip6-loopback']
        taken = {'localhost'}
        for entry in named:
            address = _address_for(entry['id'], attached[container['id']], attached, addresses, hops)
            if address is None:
                continue
            container_alias = 'c-' + label(entry['id'], 'node')[:20] if kinds[entry['id']] == 'container' else ''
            aliases = [alias for alias in (label(entry['name'], ''), container_alias) if alias and alias not in taken]
            if aliases:
                taken.update(aliases)
                lines.append(f'{address}\t' + ' '.join(aliases))
        hosts[container['id']] = '\n'.join(lines) + '\n'

    summary = {'switches': {}, 'routers': {}, 'balancers': {}, 'acls': {}, 'containers': {}}
    for switch in topo['switches']:
        network = subnets.get(switch['id'])
        ports = sorted(({'node': link['node'], 'ip': link['address'].split('/')[0]} for link in links if link['switch'] == switch['id']), key=lambda port: port['ip'])
        summary['switches'][switch['id']] = {'subnet': str(network) if network else None, 'ports': ports}
    for router in topo['routers']:
        interfaces = [{'switch': link['switch'], 'ip': link['address'].split('/')[0]} for link in links if link['node'] == router['id']]
        uplink = next((uplink for uplink in uplink_list if uplink['router'] == router['id']), None)
        summary['routers'][router['id']] = {'interfaces': interfaces, 'nat': router['nat'] and uplink is not None,
                                            'routes': len(routes.get(router['id'], []))}
    for balancer in topo['balancers']:
        entry = balancers.get(namespace('balancer', balancer['id']))
        summary['balancers'][balancer['id']] = {'vips': entry['vips'] if entry else [], 'backends': entry['backends'] if entry else []}
    for acl in topo['acls']:
        link = next((link for link in links if link['acl'] == acl['id']), None)
        summary['acls'][acl['id']] = {'node': link['node'], 'switch': link['switch'], 'interface': link['iface']} if link else {}
    for container in topo['containers']:
        networks = [{'switch': link['switch'], 'ip': link['address'].split('/')[0]} for link in links if link['node'] == container['id']]
        summary['containers'][container['id']] = {'networks': networks, 'gateway': defaults.get(container['id'])}

    new_allocations = {
        'subnets': {switch['id']: str(subnets[switch['id']]) for switch in topo['switches'] if not switch['cidr'] and switch['id'] in subnets},
        'addresses': {f'{switch_id}|{node_id}': str(address) for (node_id, switch_id), address in addresses.items()},
        'uplinks': uplinks,
    }
    return {
        'namespaces': namespaces, 'links': links, 'uplinks': uplink_list, 'routes': route_table,
        'balancers': balancers, 'acls': acl_links, 'hosts': hosts, 'summary': summary,
        'issues': {key: value for key, value in issues.items() if value}, 'allocations': new_allocations,
        'attached': sorted(attached),
    }


# --- nftables ---------------------------------------------------------------
def _match(entry, direction):
    parts = []
    if entry['cidr']:
        parts.append(('ip saddr ' if direction == 'in' else 'ip daddr ') + entry['cidr'])
    if entry['protocol'] in ('tcp', 'udp'):
        if entry['ports']:
            low, high = entry['ports']
            parts.append(f"{entry['protocol']} dport {low if low == high else f'{low}-{high}'}")
        else:
            parts.append(f"meta l4proto {entry['protocol']}")
    elif entry['protocol'] == 'icmp':
        parts.append('meta l4proto icmp')
    return ' '.join(parts)


def acl_chains(index, acl):
    """Two stateful chains (traffic into and out of the node through that port)."""
    chains = []
    for direction in ('in', 'out'):
        # Replies pass. What the connection's opener sends is held against the rules every
        # time, so a rule added later also ends connections that are already open.
        lines = ['ct direction reply ct state established accept', 'ct state related accept', 'ct state invalid drop']
        for number, entry in enumerate(acl['rules']):
            if entry['direction'] not in (direction, 'both'):
                continue
            verdict = 'accept' if entry['action'] == 'allow' else 'drop'
            match = _match(entry, direction)
            lines.append(f'{match + " " if match else ""}counter {verdict} comment "r{number}"')
        lines.append(f"counter {'accept' if acl['default'] == 'allow' else 'drop'} comment \"default\"")
        chains.append(f'chain acl{index}_{direction} {{\n' + ''.join(f'  {line}\n' for line in lines) + '}')
    return chains


def ruleset(name, info, plan_, health=None):
    """The nftables table of one namespace, or '' when it needs none."""
    health = health or {}
    chains, pre, post = [], [], []
    for index, entry in enumerate(plan_['acls'].get(name, [])):
        chains += acl_chains(index, entry['acl'])
        pre.append(f'iifname "{entry["iface"]}" jump acl{index}_in')
        post.append(f'oifname "{entry["iface"]}" jump acl{index}_out')
    if pre:
        chains.append('chain acl_pre {\n  type filter hook prerouting priority -150; policy accept;\n' + ''.join(f'  {line}\n' for line in pre) + '}')
        chains.append('chain acl_post {\n  type filter hook postrouting priority 50; policy accept;\n' + ''.join(f'  {line}\n' for line in post) + '}')
    balancer = plan_['balancers'].get(name)
    if balancer and balancer['vips']:
        live = [member for member in balancer['backends'] if health.get(member['id']) is not False]
        dispatch = []
        for number, port in enumerate(balancer['ports']):
            if not live:
                continue
            targets = []
            for slot, member in enumerate(live):
                chains.append(f'chain lb{number}_{slot} {{\n  meta l4proto {port["protocol"]} counter dnat ip to {member["ip"]}:{port["target"]} comment "{member["id"]}"\n}}')
                targets.append(f'{slot} : jump lb{number}_{slot}')
            selector = {'round-robin': 'numgen inc', 'random': 'numgen random', 'source-hash': 'jhash ip saddr'}[balancer['algorithm']]
            chains.append(f'chain lb{number} {{\n  {selector} mod {len(live)} vmap {{ {", ".join(targets)} }}\n}}')
            dispatch.append(f'ip daddr {{ {", ".join(balancer["vips"])} }} {port["protocol"]} dport {port["port"]} jump lb{number}')
        if dispatch:
            chains.append('chain lb_pre {\n  type nat hook prerouting priority dstnat; policy accept;\n' + ''.join(f'  {line}\n' for line in dispatch) + '}')
            # Replies must come back through the balancer: the backend sees its address.
            chains.append('chain lb_post {\n  type nat hook postrouting priority srcnat; policy accept;\n  ct status dnat masquerade\n}')
    if info.get('kind') == 'router' and any(uplink['ns'] == name for uplink in plan_['uplinks']):
        chains.append('chain nat_post {\n  type nat hook postrouting priority srcnat; policy accept;\n  oifname "up0" masquerade\n}')
    if not chains:
        return ''
    return 'table inet agora {\n' + '\n'.join(chains) + '\n}\n'


def root_ruleset(plan_):
    """VM side of router uplinks: masquerade to the VM's own address, never reach the VM itself."""
    if not plan_['uplinks']:
        return ''
    return ('table inet agora_uplink {\n'
            f'chain post {{\n  type nat hook postrouting priority srcnat; policy accept;\n  ip saddr {UPLINK_POOL} oifname != "u*" masquerade\n}}\n'
            'chain input {\n  type filter hook input priority 0; policy accept;\n  iifname "u*" ct state established,related accept\n  iifname "u*" drop\n}\n'
            '}\n')


def health_port(entry):
    """The port whose backends are checked, if this balancer checks any."""
    return next((port for port in entry['ports'] if port['protocol'] == 'tcp'), None) if entry['health'] else None


# --- applying ---------------------------------------------------------------
class Fabric:
    def __init__(self, work=WORK, runner=None):
        self.work = Path(work)
        self.state_path = self.work / 'network.json'
        self.hosts_dir = self.work / 'hosts'
        self.lock = threading.RLock()
        self.health = {}
        self.rules = {}  # what nft was last given, per namespace
        self.state = self._load()
        self.runner = runner or self._run
        self.checker = None
        self.modules_loaded = False

    def _load(self):
        try:
            data = json.loads(self.state_path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.state))
        os.replace(temporary, self.state_path)

    # --- commands --------------------------------------------------------
    @staticmethod
    def _run(args, stdin=None, check=True):
        result = subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=30)
        if check and result.returncode:
            raise OSError(f"{' '.join(args[:6])}: {(result.stderr or result.stdout).strip()[:300]}")
        return result

    def ip(self, *args, check=True):
        return self.runner(['ip', *args], check=check)

    def ip_json(self, *args):
        result = self.runner(['ip', '-j', *args], check=False)
        try:
            return json.loads(result.stdout or '[]') if not result.returncode else []
        except ValueError:
            return []

    def in_ns(self, name, *args, stdin=None, check=True):
        return self.runner(['ip', 'netns', 'exec', name, *args], stdin=stdin, check=check)

    def load_modules(self):
        if self.modules_loaded:
            return
        order = MODULES / 'order'
        try:
            names = [line.strip() for line in order.read_text().splitlines() if line.strip()]
        except OSError:
            names = []
        for name in names:
            module = name[:-3] if name.endswith('.ko') else name
            if (Path('/sys/module') / module.replace('-', '_')).exists():
                continue
            subprocess.run(['insmod', str(MODULES / name)], capture_output=True, check=False)
        self.modules_loaded = True

    def require_tools(self):
        if shutil.which('ip') is None or shutil.which('nft') is None:
            raise NetworkMissing()

    def reserved(self):
        """Networks of the VM itself, which switch subnets must not overlap."""
        found = []
        for entry in self.ip_json('-4', 'addr', 'show'):
            name = entry.get('ifname', '')
            if name == 'lo' or name.startswith('u'):
                continue
            for address in entry.get('addr_info', []):
                try:
                    found.append(ipaddress.ip_network(f"{address['local']}/{address['prefixlen']}", strict=False))
                except (KeyError, ValueError):
                    pass
        return found

    # --- reconciliation --------------------------------------------------
    def namespaces(self):
        """Our namespaces that exist. /run is on the VM's disk, so after a restart the files
        of the previous boot are still there, without a namespace mounted on them."""
        try:
            directory = NETNS.stat().st_dev
            return {path.name for path in NETNS.iterdir() if path.name[:4] in PREFIX.values() and path.stat().st_dev != directory}
        except OSError:
            return set()

    def _sysctl(self, name, kind, forward):
        settings = ['net/ipv6/conf/all/disable_ipv6=1', 'net/ipv6/conf/default/disable_ipv6=1',
                    f'net/ipv4/ip_forward={1 if forward else 0}']
        if kind == 'container':
            # Containers run in a user namespace that does not own this network namespace.
            settings += ['net/ipv4/ip_unprivileged_port_start=0', 'net/ipv4/ping_group_range=0 2147483647']
        script = '; '.join(f'[ -e /proc/sys/{key} ] && echo "{value}" > /proc/sys/{key}' for key, value in (setting.split('=', 1) for setting in settings))
        self.in_ns(name, 'sh', '-c', script + '; true')

    def _in_use(self, name):
        result = self.ip('netns', 'pids', name, check=False)
        return not result.returncode and bool((result.stdout or '').strip())

    def _links(self, name):
        return {entry.get('ifname'): entry for entry in self.ip_json('-n', name, 'link', 'show')}

    def _addresses(self, name, iface):
        found = set()
        for entry in self.ip_json('-n', name, '-4', 'addr', 'show', 'dev', iface):
            for address in entry.get('addr_info', []):
                found.add(f"{address['local']}/{address['prefixlen']}")
        return found

    def _apply(self, plan_):
        desired = plan_['namespaces']
        current = self.namespaces()
        for name in sorted(current - set(desired)):
            self.rules.pop(name, None)
            if name.startswith(PREFIX['container']) and self._in_use(name):
                # A running container stays in its namespace: unplug it, so that it can be
                # plugged in again without a restart.
                for iface in self._links(name):
                    if iface.startswith('n'):
                        self.ip('-n', name, 'link', 'del', iface, check=False)
                self.in_ns(name, 'nft', '-f', '-', stdin='table inet agora\ndelete table inet agora\n')
                continue
            self.ip('netns', 'del', name, check=False)
        for name, info in sorted(desired.items()):
            if name not in current:
                self.rules.pop(name, None)
                (NETNS / name).unlink(missing_ok=True)
                self.ip('netns', 'add', name)
            self._sysctl(name, info['kind'], info.get('forward', False))
            self.ip('-n', name, 'link', 'set', 'lo', 'up')
            if info['kind'] == 'switch':
                if 'br0' not in self._links(name):
                    self.ip('-n', name, 'link', 'add', 'br0', 'type', 'bridge', 'stp_state', '0')
                self.ip('-n', name, 'link', 'set', 'br0', 'up')
        # veth pairs between endpoints and switches
        wanted = {}
        for link in plan_['links']:
            wanted.setdefault(link['ns'], set()).add(link['iface'])
            wanted.setdefault(link['peer_ns'], set()).add(link['peer'])
        for uplink in plan_['uplinks']:
            wanted.setdefault(uplink['ns'], set()).add('up0')
        for name in desired:
            prefix = 'p' if desired[name]['kind'] == 'switch' else None
            for iface in self._links(name):
                stale = (iface.startswith('p') if prefix else (iface.startswith('n') or iface == 'up0'))
                if stale and len(iface) <= 9 and iface not in wanted.get(name, set()):
                    self.ip('-n', name, 'link', 'del', iface, check=False)
        for link in plan_['links']:
            node, peer = self._links(link['ns']), self._links(link['peer_ns'])
            if link['iface'] in node and link['peer'] not in peer:
                self.ip('-n', link['ns'], 'link', 'del', link['iface'], check=False)
                node = {}
            if link['peer'] in peer and link['iface'] not in node:
                self.ip('-n', link['peer_ns'], 'link', 'del', link['peer'], check=False)
            if link['iface'] not in node or link['peer'] not in peer:
                self.ip('link', 'add', link['iface'], 'netns', link['ns'], 'type', 'veth', 'peer', 'name', link['peer'], 'netns', link['peer_ns'])
            self.ip('-n', link['peer_ns'], 'link', 'set', link['peer'], 'master', 'br0', 'up')
            have = self._addresses(link['ns'], link['iface'])
            for address in have - {link['address']}:
                self.ip('-n', link['ns'], 'addr', 'del', address, 'dev', link['iface'], check=False)
            if link['address'] not in have:
                self.ip('-n', link['ns'], 'addr', 'add', link['address'], 'dev', link['iface'])
            self.ip('-n', link['ns'], 'link', 'set', link['iface'], 'up')
        # router uplinks to the VM
        root_links = {entry.get('ifname') for entry in self.ip_json('link', 'show')}
        roots = {uplink['root'] for uplink in plan_['uplinks']}
        for iface in root_links:
            if iface and iface.startswith('u') and len(iface) == 9 and re.fullmatch(r'u[0-9a-f]{8}', iface) and iface not in roots:
                self.ip('link', 'del', iface, check=False)
        for uplink in plan_['uplinks']:
            node = self._links(uplink['ns'])
            if uplink['root'] not in root_links or 'up0' not in node:
                self.ip('link', 'del', uplink['root'], check=False)
                self.ip('-n', uplink['ns'], 'link', 'del', 'up0', check=False)
                self.ip('link', 'add', uplink['root'], 'type', 'veth', 'peer', 'name', 'up0', 'netns', uplink['ns'])
            self.ip('addr', 'replace', uplink['root_address'], 'dev', uplink['root'])
            self.ip('link', 'set', uplink['root'], 'up')
            have = self._addresses(uplink['ns'], 'up0')
            for address in have - {uplink['address']}:
                self.ip('-n', uplink['ns'], 'addr', 'del', address, 'dev', 'up0', check=False)
            if uplink['address'] not in have:
                self.ip('-n', uplink['ns'], 'addr', 'add', uplink['address'], 'dev', 'up0')
            self.ip('-n', uplink['ns'], 'link', 'set', 'up0', 'up')
        if plan_['uplinks']:
            Path('/proc/sys/net/ipv4/ip_forward').write_text('1')
        # routes
        for name in desired:
            if desired[name]['kind'] == 'switch':
                continue
            want = {(destination, gateway) for destination, gateway in plan_['routes'].get(name, [])}
            have = set()
            for entry in self.ip_json('-n', name, '-4', 'route', 'show', 'proto', 'static'):
                have.add((entry.get('dst'), entry.get('gateway')))
            for destination, gateway in have - want:
                self.ip('-n', name, 'route', 'del', destination, check=False)
            for destination, gateway in sorted(want - have):
                self.ip('-n', name, 'route', 'replace', destination, 'via', gateway, 'proto', 'static')
        # rules
        for name, info in desired.items():
            if info['kind'] == 'switch':
                continue
            self._ruleset(name, info, plan_)
        rules = root_ruleset(plan_)
        self.runner(['nft', '-f', '-'], stdin='table inet agora_uplink\ndelete table inet agora_uplink\n' + rules)
        # hosts files keep their inode: containers bind mount them.
        self.hosts_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        for container_id, text in plan_['hosts'].items():
            path = self.hosts_path(container_id)
            with open(path, 'a+') as handle:
                handle.seek(0)
                if handle.read() != text:
                    handle.seek(0)
                    handle.truncate()
                    handle.write(text)
            os.chmod(path, 0o644)

    def _ruleset(self, name, info, plan_):
        text = ruleset(name, info, plan_, self.health.get(info['object']))
        # Loading the same rules again would only reset their counters and the rotation.
        if self.rules.get(name) == text:
            return
        self.rules.pop(name, None)
        self.in_ns(name, 'nft', '-f', '-', stdin='table inet agora\ndelete table inet agora\n' + text)
        self.rules[name] = text

    def hosts_path(self, container_id):
        return self.hosts_dir / short(container_id)

    # --- public ----------------------------------------------------------
    def apply(self, raw, basis=None):
        topo = topology(raw)
        if basis is not None and (type(basis) is not int or basis < 0):
            raise ValueError('네트워크 구성의 기준 버전을 확인하세요.')
        with self.lock:
            last = self.state.get('basis')
            # Two members may send the drawing as they saw it; an older view arriving late is
            # ignored, but only briefly, so a canvas whose revisions restart is never stuck.
            recent = time.time() * 1000 - (self.state.get('appliedAt') or 0) < STALE_WINDOW * 1000
            if basis is not None and type(last) is int and basis < last and recent:
                return self.summary(stale=True)
            fingerprint = digest(topo)
            if fingerprint == self.state.get('hash') and self.state.get('applied') and self.namespaces() >= set(self.state.get('namespaces', [])):
                if basis is not None:
                    self.state['basis'] = basis
                return self.summary()
            self.require_tools()
            self.load_modules()
            planned = plan(topo, self.state.get('allocations'), self.reserved())
            self.state.update({'topology': topo, 'hash': fingerprint, 'allocations': planned['allocations'], 'applied': False,
                               'summary': planned['summary'], 'issues': planned['issues'], 'namespaces': sorted(planned['namespaces']),
                               'attached': planned['attached']})
            if basis is not None:
                self.state['basis'] = basis
            self._save()
            # Results of checks that are no longer made must not keep a backend out.
            checked = {entry['object']: {member['id'] for member in entry['backends']} for entry in planned['balancers'].values() if health_port(entry)}
            self.health = {key: {member: up for member, up in value.items() if member in checked[key]} for key, value in self.health.items() if key in checked}
            self._apply(planned)
            self.state['applied'] = True
            self.state['appliedAt'] = int(time.time() * 1000)
            self._save()
            self.planned = planned
            self._ensure_checker()
            return self.summary()

    def restore(self):
        """After a VM boot the namespaces are gone; build them again from the last topology."""
        with self.lock:
            topo = self.state.get('topology')
            if not topo:
                return
            self.state['applied'] = False
            try:
                self.apply(topo)
            except (OSError, ValueError, NetworkMissing, subprocess.SubprocessError):
                pass

    def attached(self, container_id):
        with self.lock:
            return container_id in set(self.state.get('attached') or [])

    def ready(self, container_id):
        return namespace('container', container_id) in self.namespaces()

    def netns_path(self, container_id):
        return str(NETNS / namespace('container', container_id))

    def summary(self, stale=False):
        with self.lock:
            summary = json.loads(json.dumps(self.state.get('summary') or {}))
            for balancer_id, entry in (summary.get('balancers') or {}).items():
                health = self.health.get(balancer_id, {})
                for member in entry.get('backends', []):
                    member['healthy'] = health.get(member['id'])
            result = {'hash': self.state.get('hash'), 'basis': self.state.get('basis'), 'applied': bool(self.state.get('applied')),
                      'issues': self.state.get('issues') or {}, **summary}
            if stale:
                result['stale'] = True
            return result

    def details(self, object_id):
        """Live counters and tables of one node, for the object that is open on a screen."""
        with self.lock:
            topo = self.state.get('topology') or {}
            kinds = {entry['id']: kind for kind, key in (('switch', 'switches'), ('router', 'routers'), ('balancer', 'balancers'), ('container', 'containers'), ('acl', 'acls')) for entry in topo.get(key, [])}
            kind = kinds.get(object_id)
            if kind is None:
                return {'object': object_id, 'present': False}
            planned = getattr(self, 'planned', None)
        result = {'object': object_id, 'present': True, 'kind': kind}
        if kind == 'acl':
            link = (self.state.get('summary') or {}).get('acls', {}).get(object_id) or {}
            node = link.get('node')
            if not node:
                return result
            name = namespace(kinds[node], node)
            hits = {}
            index = next((i for i, entry in enumerate((planned or {}).get('acls', {}).get(name, [])) if entry['acl']['id'] == object_id), None)
            if index is not None:
                for direction in ('in', 'out'):
                    for entry in self._nft_rules(name, f'acl{index}_{direction}'):
                        comment = entry.get('comment')
                        if comment:
                            key = f'{direction}:{comment}'
                            hits[key] = hits.get(key, 0) + entry.get('packets', 0)
            result['hits'] = hits
            return result
        name = namespace(kind, object_id)
        if name not in self.namespaces():
            return result
        links = self.ip_json('-s', '-n', name, 'link', 'show')
        result['interfaces'] = [{'name': entry.get('ifname'), 'state': entry.get('operstate'), 'mac': entry.get('address'),
                                 'rx': ((entry.get('stats64') or {}).get('rx') or {}).get('bytes', 0),
                                 'tx': ((entry.get('stats64') or {}).get('tx') or {}).get('bytes', 0)}
                                for entry in links if entry.get('ifname') not in ('lo',)]
        if kind == 'switch':
            ports = {('p' + short(node)): node for node in [link['node'] for link in (planned or {}).get('links', []) if link['switch'] == object_id]}
            fdb = []
            for entry in self.runner_json(['bridge', '-j', '-n', name, 'fdb', 'show', 'br', 'br0']):
                if entry.get('state') == 'permanent' or 'self' in (entry.get('flags') or []):
                    continue
                port = entry.get('ifname')
                fdb.append({'mac': entry.get('mac'), 'port': port, 'node': ports.get(port)})
            result['macs'] = fdb[:256]
        else:
            result['routes'] = [{'dst': entry.get('dst'), 'via': entry.get('gateway'), 'dev': entry.get('dev')}
                                for entry in self.ip_json('-n', name, '-4', 'route', 'show')]
        if kind == 'balancer':
            connections = {}
            for chain in self._nft_chains(name):
                if re.fullmatch(r'lb\d+_\d+', chain):
                    for entry in self._nft_rules(name, chain):
                        if entry.get('comment'):
                            connections[entry['comment']] = connections.get(entry['comment'], 0) + entry.get('packets', 0)
            result['connections'] = connections
            result['health'] = self.health.get(object_id, {})
        return result

    def runner_json(self, args):
        result = self.runner(args, check=False)
        try:
            return json.loads(result.stdout or '[]') if not result.returncode else []
        except ValueError:
            return []

    def _nft(self, name, *args):
        result = self.in_ns(name, 'nft', '-j', *args, check=False)
        try:
            return json.loads(result.stdout or '{}').get('nftables', []) if not result.returncode else []
        except ValueError:
            return []

    def _nft_chains(self, name):
        return [entry['chain']['name'] for entry in self._nft(name, 'list', 'table', 'inet', 'agora') if 'chain' in entry]

    def _nft_rules(self, name, chain):
        found = []
        for entry in self._nft(name, 'list', 'chain', 'inet', 'agora', chain):
            current = entry.get('rule')
            if not current:
                continue
            packets = 0
            for expression in current.get('expr', []):
                if isinstance(expression, dict) and 'counter' in expression:
                    packets = expression['counter'].get('packets', 0)
            found.append({'comment': current.get('comment'), 'packets': packets})
        return found

    # --- health checks ---------------------------------------------------
    def _ensure_checker(self):
        if self.checker and self.checker.is_alive():
            return
        if not any(health_port(entry) for entry in getattr(self, 'planned', {}).get('balancers', {}).values()):
            return
        self.checker = threading.Thread(target=self._check_loop, daemon=True)
        self.checker.start()

    def _check_loop(self):
        while True:
            time.sleep(HEALTH_INTERVAL)
            try:
                if not self.check_once():
                    return
            except (OSError, ValueError, subprocess.SubprocessError):
                pass

    def check_once(self):
        """One round of TCP checks from inside each balancer. Returns False when nothing needs checking."""
        with self.lock:
            planned = getattr(self, 'planned', None)
            balancers = [(name, entry) for name, entry in (planned or {}).get('balancers', {}).items() if health_port(entry)]
            if not balancers:
                self.checker = None  # the next balancer that wants checks starts it again
                return False
        for name, entry in balancers:
            port = health_port(entry)
            targets = {member['id']: (member['ip'], port['target']) for member in entry['backends']}
            results = probe(name, targets)
            with self.lock:
                if getattr(self, 'planned', None) is not planned:
                    return True  # the drawing changed meanwhile
                if results != self.health.get(entry['object'], {}):
                    self.health[entry['object']] = results
                    if name in self.namespaces():
                        self._ruleset(name, planned['namespaces'][name], planned)
        return True


def probe(name, targets, timeout=HEALTH_TIMEOUT):
    """TCP connect checks from inside a namespace, all at once, on a thread of their own."""
    results = {}

    def work():
        with open(NETNS / name) as handle:
            os.setns(handle.fileno(), os.CLONE_NEWNET)
        selector = selectors.DefaultSelector()
        sockets = {}
        for key, address in targets.items():
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            code = sock.connect_ex(address)
            if code in (0, 115, 11):  # connected, EINPROGRESS, EAGAIN
                selector.register(sock, selectors.EVENT_WRITE, key)
                sockets[key] = sock
            else:
                results[key] = False
                sock.close()
        deadline = time.monotonic() + timeout
        while sockets and time.monotonic() < deadline:
            for selected, _ in selector.select(max(0, deadline - time.monotonic())):
                key = selected.data
                sock = sockets.pop(key)
                selector.unregister(sock)
                results[key] = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
                sock.close()
        for key, sock in sockets.items():
            results[key] = False
            sock.close()
        selector.close()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout + 2)
    return {key: results.get(key, False) for key in targets}
