#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime slice add/remove for the parallel-network scenario.

在已启动的 Mininet 拓扑上热加/删切片（L3VPN / L2VPN），不重启拓扑：

* 端点接入：云主机 netns 里的 veth / bridge VLAN / VXLAN / 上联 VLAN / 地址；
* E 表项：vlan_map、vrf_map / l2_tunnel、local_sid、l3_fib / l2_bum / l2_rep_sid；
* L2 BUM：multicast group（VLAN×2）、node、associate；
* 路由器/云主机路由：C 的 SID 邻居与业务前缀路由、云主机的 ip rule/route；
* 校验：ID 范围与唯一性、站点合法、P4 表容量（l2_rep_sid 等）；
* 回滚：add 中途失败时逆序清理已下发的配置。

不包含：修改已有切片的站点集合、改切片类型/ID；运行时状态不写回
config JSON（重启丢失）。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from parallel.bmv2 import mc_handles, switch_cli
from parallel.config import (MAX_SLICE_ID, VLAN_OFFSET, Network,
                             ParallelConfig, TePath, config_has_network,
                             config_network_ids, persist_network,
                             unpersist_network)
from parallel.control import (_action_name, _add, _cmd, _core_next,
                              _host_intf, _host_mac, _port_maps, _run_ip,
                              _set_addr, _site_macs)
from parallel.evpn import build_evpn_routes, validate_evpn_routes
from parallel.p4 import runtime_names
from parallel.topology import c_name, cloud_name, e_name, s1_name

#: P4 表容量，和 p4src/parallel_vpn.p4 中的 size 保持一致。
TABLE_SIZES = {
    'l2_rep_sid': 4096,
    'l2_bum': 1024,
    'local_sid': 4096,
    'vlan_map': 4096,
    'vrf_map': 16384,
    'l3_fib': 65536,
    'l2_tunnel': 65536,
}

_ENTRY_RE = re.compile(r'Dumping entry (0x[0-9a-fA-F]+)\n(.*?)(?=\nDumping entry |\Z)',
                       re.S)


class HotplugError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def _capacity_usage(cfg, extra_networks):
    """按站点估算每台 E 的表项使用量（取最坏站点）。"""
    networks = list(cfg.networks) + list(extra_networks)
    usage = {name: 0 for name in TABLE_SIZES}
    for site in cfg.sites:
        per = {name: 0 for name in TABLE_SIZES}
        for network in networks:
            if site.abbr not in network.sites:
                continue
            size = len(network.sites)
            if network.vpn == 'l3':
                per['l3_fib'] += 2 * size + 5   # S 前缀 + 4 个 /128 + S underlay + public
                per['vrf_map'] += size
            else:
                per['l2_tunnel'] += (size - 1) * 4
                per['l2_rep_sid'] += size - 1
                per['l2_bum'] += 1
            per['local_sid'] += 1
            per['vlan_map'] += 1
        for name, value in per.items():
            usage[name] = max(usage[name], value)
    return usage


def validate_slice(cfg: ParallelConfig, net_id: int, vpn: str,
                   sites) -> Network:
    try:
        net_id = int(net_id)
    except (TypeError, ValueError):
        raise HotplugError('切片 ID 必须是整数: %r' % (net_id,))
    vpn = str(vpn).lower()
    if vpn not in ('l3', 'l2'):
        raise HotplugError('切片类型必须是 l3/l2: %s' % vpn)
    if not 1 <= net_id <= MAX_SLICE_ID:
        raise HotplugError('切片 ID 必须在 1-%d: %d'
                           % (MAX_SLICE_ID, net_id))
    if any(item.id == net_id for item in cfg.networks):
        raise HotplugError('切片 %d 已存在' % net_id)
    sites = [str(item) for item in (sites or [])]
    if not sites:
        raise HotplugError('切片站点不能为空')
    if len(set(sites)) != len(sites):
        raise HotplugError('切片站点重复: %s' % ','.join(sites))
    known = {site.abbr for site in cfg.sites}
    missing = [abbr for abbr in sites if abbr not in known]
    if missing:
        raise HotplugError('未知站点: %s' % ','.join(missing))
    network = Network(id=net_id, vpn=vpn, vlan=net_id + VLAN_OFFSET,
                      sites=tuple(sites))
    te_paths = [path for path in cfg.te_paths
                if path.network == net_id]
    if te_paths and vpn != 'l3':
        raise HotplugError('切片 %d 配置了 TE 路径，只支持 L3VPN' % net_id)
    for path in te_paths:
        for name in (path.src, path.dst):
            if name not in sites:
                raise HotplugError('切片 %d 的 TE 路径站点 %s 必须是切片成员'
                                   % (net_id, name))
        if path.via not in known:
            raise HotplugError('TE 路径 waypoint 未知站点: %s' % path.via)
    usage = _capacity_usage(cfg, [network])
    for name, value in usage.items():
        if value > TABLE_SIZES[name]:
            raise HotplugError('P4 表 %s 容量不足: 需要 %d > %d'
                               % (name, value, TABLE_SIZES[name]))
    return network


def slice_usage(cfg: ParallelConfig) -> Dict[str, int]:
    return _capacity_usage(cfg, [])


# ---------------------------------------------------------------------------
# E 表项
# ---------------------------------------------------------------------------

def _l2_remote(cfg, network, routes, site):
    remote_mac_routes = [
        (cfg.site(route.origin), route)
        for route in routes.mac_ip_routes(network.id)
        if route.origin != site.abbr]
    remote_mac_routes.sort(key=lambda item: item[0].id)
    remote_sites, seen = [], set()
    for remote_site, _ in remote_mac_routes:
        if remote_site.id not in seen:
            seen.add(remote_site.id)
            remote_sites.append(remote_site)
    return remote_mac_routes, remote_sites


def _l3_entries(cfg, network, site, routes, switch_ports, macs, net):
    e = e_name(site)
    s1 = s1_name(site)
    c = c_name(site)
    e_ports = switch_ports[e]
    c_port = e_ports[c]
    c_dmac = _host_mac(net.get(c), e)
    e_s1_mac = macs[site.abbr]['e_s1']
    e_c_mac = macs[site.abbr]['e_c']

    entries = [('vlan_map', 'map_l3', [network.vlan], [network.id])]
    l3_routes = sorted(routes.l3_routes(), key=lambda r: (r.vni, r.prefix))
    for route in l3_routes:
        entries.append(('vrf_map', 'map_vrf', [route.prefix], [route.vni]))
    for route in l3_routes:
        if route.origin == site.abbr:
            entries.append(('l3_fib', 'forward_l3',
                            [network.id, route.prefix],
                            [e_ports[s1], e_s1_mac,
                             cfg.cloud_mac(network, site, 1, 1),
                             network.vlan]))
        else:
            local = routes.l3_route(network.id, site.abbr)
            target = cfg.site(route.origin)
            via = cfg.te_via(network, site, target)
            if via is not None:
                entries.append((
                    'l3_fib', 'srv6_encap_te',
                    [network.id, route.prefix],
                    [local.sid, route.sid, cfg.srv6_sid(network, via),
                     e_c_mac, c_dmac, c_port]))
            else:
                entries.append((
                    'l3_fib', 'srv6_encap',
                    [network.id, route.prefix],
                    [local.sid, route.sid, e_c_mac, c_dmac, c_port]))
    for host_id in cfg.host_ids():
        for endpoint in cfg.endpoint_ids():
            entries.append(('l3_fib', 'forward_l3',
                            [network.id,
                             '%s/128' % cfg.cloud_address(
                                 network, site, host_id, endpoint)],
                            [e_ports[s1], e_s1_mac,
                             cfg.cloud_mac(network, site, host_id, endpoint),
                             network.vlan]))
    local = routes.l3_route(network.id, site.abbr)
    entries.append(('local_sid', 'srv6_decap',
                    ['%s/128' % local.sid],
                    [network.id, e_ports[s1], e_s1_mac,
                     cfg.cloud_mac(network, site, 1, 1), network.vlan]))
    for target in cfg.network_sites(network):
        entries.append(('l3_fib', 'forward_l3',
                        [network.id, cfg.underlay_network(target)],
                        [c_port, e_c_mac, c_dmac, 0]))
    entries.append(('l3_fib', 'forward_l3',
                    [network.id, '2001:255:0:100::/64'],
                    [c_port, e_c_mac, c_dmac, 0]))
    return entries


def _l2_entries(cfg, network, site, routes, switch_ports, macs, net):
    e = e_name(site)
    s1 = s1_name(site)
    c = c_name(site)
    e_ports = switch_ports[e]
    c_port = e_ports[c]
    c_dmac = _host_mac(net.get(c), e)
    e_s1_mac = macs[site.abbr]['e_s1']
    e_c_mac = macs[site.abbr]['e_c']

    remote_mac_routes, _ = _l2_remote(cfg, network, routes, site)
    entries = [('vlan_map', 'map_l2', [network.vlan], None)]
    if cfg.l2_tunnel == 'srv6':
        local_route = routes.imet_route(network.id, site.abbr)
        entries.append(('local_sid', 'srv6_l2_decap',
                        ['%s/128' % local_route.sid],
                        [e_ports[s1], network.vlan]))
        for remote_site, mac_route in remote_mac_routes:
            remote_route = routes.imet_route(network.id, remote_site.abbr)
            entries.append(('l2_tunnel', 'srv6_l2_encap',
                            [network.vlan, mac_route.mac],
                            [local_route.sid, remote_route.sid,
                             e_c_mac, c_dmac, c_port]))
        # l2_bum / l2_rep_sid 连同 multicast group 由 _add_bum 单独安装
    else:
        # VXLAN fallback：仅已知单播，无 BUM multicast group。
        src_ip = 'fd00:0:%d:1::2' % site.id
        for remote_site, mac_route in remote_mac_routes:
            dst_ip = 'fd00:0:%d:1::2' % remote_site.id
            entries.append(('l2_tunnel', 'vxlan_encap',
                            [network.vlan, mac_route.mac],
                            [src_ip, dst_ip, e_c_mac, c_dmac, c_port,
                             network.id]))
        entries.append(('vxlan_map', 'vxlan_decap',
                        [network.id], [e_ports[s1]]))
    return entries


def _slice_entries(cfg, network, site, routes, switch_ports, macs, net):
    if network.vpn == 'l3':
        return _l3_entries(cfg, network, site, routes, switch_ports, macs, net)
    return _l2_entries(cfg, network, site, routes, switch_ports, macs, net)


def _apply_entries(net, site, names, entries):
    switch = net.get(e_name(site))
    cmds = [_cmd(names['tables'][t], _action_name(names, t, a), keys, params)
            for t, a, keys, params in entries]
    switch_cli(switch.thrift_port, cmds)


def _dump_handles(switch, table, match):
    output = switch_cli(switch.thrift_port,
                        ['table_dump %s' % table])
    return [handle for handle, block in _ENTRY_RE.findall(output)
            if match(block)]


def _delete_slice_entries(net, cfg, site, names, network):
    """按 entry handle 删除该切片在 E 上的表项（CLI 只支持按 handle 删）。"""
    switch = net.get(e_name(site))
    vlan_hex = '%x' % network.vlan
    vrf = '%04x' % network.id
    # 地址里的网络号按十进制文本写进 IPv6 组，而 dump 是十六进制
    prefix_hex = '240aa806%04x' % int(str(network.id), 16)
    sid_tail = '%04x/128' % network.id

    def vlan_match(text):
        return bool(re.search(r'EXACT\s+0*%s\b' % vlan_hex, text))

    sid_match = lambda text: sid_tail in text
    if network.vpn == 'l3':
        matchers = {
            'vlan_map': vlan_match,
            'vrf_map': lambda text: prefix_hex in text,
            'l3_fib': lambda text: bool(
                re.search(r'vrf_id:\s*EXACT\s+%s\b' % vrf, text)),
            'local_sid': sid_match,
        }
    else:
        matchers = {
            'vlan_map': vlan_match,
            'l2_tunnel': vlan_match,
            'local_sid': sid_match,
        }
        if cfg.l2_tunnel == 'srv6':
            matchers.update({
                'l2_bum': vlan_match,
                'l2_rep_sid': vlan_match,
            })
        else:
            matchers['vxlan_map'] = lambda text: bool(
                re.search(r'EXACT\s+0*%x\b' % network.id, text))
    for table, match in matchers.items():
        handles = _dump_handles(switch, names['tables'][table], match)
        if handles:
            switch_cli(switch.thrift_port,
                       ['table_delete %s %d'
                        % (names['tables'][table], int(handle, 16))
                        for handle in handles])


# ---------------------------------------------------------------------------
# L2 BUM（multicast group）
# ---------------------------------------------------------------------------

def _mc_group_nodes(output, group_id):
    """从 mc_dump 输出里取某 group 的 node handle 列表；group 不存在返回 None。"""
    marker = 'mgrp(%d)' % int(group_id)
    if marker not in output:
        return None
    after = output.split(marker, 1)[1]
    handles = []
    for line in after.splitlines()[1:]:
        if line.startswith('mgrp(') or line.startswith('===='):
            break
        match = re.search(r'L1h=(\d+)', line)
        if match:
            handles.append(int(match.group(1)))
    return handles


def _add_bum(net, cfg, network, site, routes, names, switch_ports, macs):
    e = e_name(site)
    e_ports = switch_ports[e]
    c_port = e_ports[c_name(site)]
    _, remote_sites = _l2_remote(cfg, network, routes, site)
    local_route = routes.imet_route(network.id, site.abbr)
    e_c_mac = macs[site.abbr]['e_c']
    c_dmac = _host_mac(net.get(c_name(site)), e)
    group_id = network.vlan * 2

    switch = net.get(e)
    cmds = ['mc_mgrp_create %d' % group_id]
    for remote_site in remote_sites:
        cmds.append('mc_node_create %d %d' % (remote_site.id, c_port))
    output = switch_cli(switch.thrift_port, cmds)
    handles = mc_handles(output)
    if len(handles) != len(remote_sites):
        raise HotplugError('%s: multicast node 句柄数不匹配 %d != %d'
                           % (e, len(handles), len(remote_sites)))
    if handles:
        switch_cli(switch.thrift_port,
                   ['mc_node_associate %d %d' % (group_id, handle)
                    for handle in handles])

    cmds = []
    _add(cmds, names, 'l2_bum', 'set_l2_bum',
         [network.vlan, e_ports[s1_name(site)]], [group_id])
    for remote_site in remote_sites:
        remote_route = routes.imet_route(network.id, remote_site.abbr)
        _add(cmds, names, 'l2_rep_sid', 'srv6_l2_encap_egress',
             [network.vlan, remote_site.id],
             [local_route.sid, remote_route.sid, e_c_mac, c_dmac])
    switch_cli(switch.thrift_port, cmds)


def _del_bum(net, network, site):
    switch = net.get(e_name(site))
    group_id = network.vlan * 2
    output = switch_cli(switch.thrift_port, ['mc_dump'])
    handles = _mc_group_nodes(output, group_id)
    if handles is None:
        return
    # BMv2 的 mc_mgrp_destroy 会连同该组关联的 node 一起回收，不能再单独
    # mc_node_destroy（会报 node 不存在，CLI 直接抛异常）。
    switch_cli(switch.thrift_port, ['mc_mgrp_destroy %d' % group_id])


# ---------------------------------------------------------------------------
# 云主机端点 / 路由
# ---------------------------------------------------------------------------

def _add_cloud_endpoints(net, cfg, network, site):
    for host_id in cfg.host_ids():
        cloud = net.get(cloud_name(site, host_id))
        bridge = cfg.bridge_name(site, host_id)
        parent = _host_intf(cloud, s1_name(site))
        peer_id = cfg.underlay_peer(host_id)
        underlay = (_host_intf(cloud, cloud_name(site, peer_id))
                    if peer_id is not None else None)
        for endpoint in cfg.endpoint_ids():
            ep = cfg.endpoint_ifname(site, host_id, endpoint, network)
            tap = cfg.tap_ifname(site, host_id, endpoint, network)
            mac = cfg.cloud_mac(network, site, host_id, endpoint)
            vm = (net.get(cfg.vm_name(site, host_id, endpoint))
                  if cfg.vm_netns else None)
            if vm is not None:
                vm.cmd('ip link del %s 2>/dev/null || true' % ep)
            cloud.cmd('ip link del %s 2>/dev/null || true' % ep)
            cloud.cmd('ip link del %s 2>/dev/null || true' % tap)
            _run_ip(cloud, 'ip link add %s type veth peer name %s'
                    % (ep, tap), '创建端点 veth')
            _run_ip(cloud, 'ip link set dev %s master %s' % (tap, bridge),
                    '端点接入宿主机桥')
            _run_ip(cloud, 'bridge vlan add dev %s vid %d pvid untagged'
                    % (tap, network.vlan), '配置 tap 的 VLAN')
            cloud.cmd('bridge vlan del dev %s vid 1 2>/dev/null || true' % tap)
            cloud.cmd('sysctl -qw net.ipv6.conf.%s.disable_ipv6=1' % tap)
            _run_ip(cloud, 'ip link set dev %s up' % tap, '启用 tap')
            if vm is not None:
                _run_ip(cloud, 'ip link set dev %s netns %d'
                        % (ep, int(vm.pid)), '端点移入 VM netns')
                _run_ip(vm, 'ip link set dev %s address %s mtu %d'
                        % (ep, mac, cfg.endpoint_mtu), '配置端点 MAC/MTU')
                _run_ip(vm, 'ip link set dev %s up' % ep, '启用端点')
                node = vm
            else:
                _run_ip(cloud, 'ip link set dev %s address %s mtu %d'
                        % (ep, mac, cfg.endpoint_mtu), '配置端点 MAC/MTU')
                _run_ip(cloud, 'ip link set dev %s up' % ep, '启用端点')
                node = cloud
            _set_addr(node, ep,
                      cfg.cloud_address(network, site, host_id, endpoint)
                      + '/64', noprefixroute=True)
            _run_ip(cloud, 'bridge fdb replace %s dev %s master static'
                    % (mac, tap), '本机 VM 静态 FDB')

        if underlay is not None:
            vx = cfg.vxlan_ifname(site, host_id, network)
            cloud.cmd('ip link del %s 2>/dev/null || true' % vx)
            _run_ip(cloud,
                    'ip link add %s type vxlan id %d local %s remote %s '
                    'dev %s dstport 4789 nolearning'
                    % (vx, network.id,
                       cfg.underlay_address(site, host_id),
                       cfg.underlay_address(site, peer_id),
                       underlay.name), '创建 VXLAN')
            _run_ip(cloud, 'ip link set dev %s mtu %d'
                    % (vx, cfg.endpoint_mtu), '设置 VXLAN MTU')
            _run_ip(cloud, 'ip link set dev %s master %s' % (vx, bridge),
                    'VXLAN 接入宿主机桥')
            _run_ip(cloud, 'bridge vlan add dev %s vid %d pvid untagged'
                    % (vx, network.vlan), '配置 VXLAN 口 VLAN')
            cloud.cmd('bridge vlan del dev %s vid 1 2>/dev/null || true' % vx)
            _run_ip(cloud, 'bridge link set dev %s learning off' % vx,
                    '关闭 VXLAN 口学习')
            cloud.cmd('sysctl -qw net.ipv6.conf.%s.disable_ipv6=1' % vx)
            _run_ip(cloud, 'ip link set dev %s type vxlan tos inherit' % vx,
                    'VXLAN 外层继承 DSCP')
            _run_ip(cloud, 'ip link set dev %s up' % vx, '启用 VXLAN')
            for endpoint in cfg.endpoint_ids():
                peer_mac = cfg.cloud_mac(network, site, peer_id, endpoint)
                _run_ip(cloud,
                        'bridge fdb replace %s dev %s master static'
                        % (peer_mac, vx), '对端 VM 静态 FDB')

        if host_id == 1:
            _run_ip(cloud, 'ip link set dev %s master %s'
                    % (parent.name, bridge), '上联接入宿主机桥')
            _run_ip(cloud, 'bridge vlan add dev %s vid %d'
                    % (parent.name, network.vlan), '配置上联 tagged VLAN')


def _del_cloud_endpoints(net, cfg, network, site):
    for host_id in cfg.host_ids():
        cloud = net.get(cloud_name(site, host_id))
        if cfg.vm_netns:
            for endpoint in cfg.endpoint_ids():
                vm = net.get(cfg.vm_name(site, host_id, endpoint))
                vm.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                       % (20000 + network.id))
                vm.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                       % cfg.endpoint_rule_priority(network, host_id,
                                                    endpoint))
                vm.cmd('ip link del %s 2>/dev/null || true'
                       % cfg.endpoint_ifname(site, host_id, endpoint,
                                             network))
                cloud.cmd('ip link del %s 2>/dev/null || true'
                          % cfg.tap_ifname(site, host_id, endpoint,
                                           network))
        else:
            cloud.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                      % (20000 + network.id))
            for endpoint in cfg.endpoint_ids():
                cloud.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                          % cfg.endpoint_rule_priority(network, host_id,
                                                       endpoint))
            for endpoint in cfg.endpoint_ids():
                cloud.cmd('ip link del %s 2>/dev/null || true'
                          % cfg.endpoint_ifname(site, host_id, endpoint,
                                                network))
        cloud.cmd('ip link del %s 2>/dev/null || true'
                  % cfg.vxlan_ifname(site, host_id, network))
        if host_id == 1:
            parent = _host_intf(cloud, s1_name(site))
            cloud.cmd('bridge vlan del dev %s vid %d 2>/dev/null || true'
                      % (parent.name, network.vlan))


def _add_slice_routes(net, cfg, network, site, macs):
    """C 路由器 + 云主机的路由/规则（只加这一个切片）。"""
    c = net.get(c_name(site))
    c_e = _host_intf(c, e_name(site))
    fake_e = 'fd00:0:%d:1::2' % site.id
    fake_mac = macs[site.abbr]['e_c']
    if network.vpn == 'l3':
        c.cmd('ip -6 neigh replace %s lladdr %s dev %s nud permanent'
              % (cfg.srv6_sid(network, site), fake_mac, c_e.name))
    else:
        c.cmd('ip -6 neigh replace %s lladdr %s dev %s nud permanent'
              % (cfg.l2_sid(network, site), fake_mac, c_e.name))

    if network.vpn == 'l3':
        c.cmd('ip -6 route replace %s via %s dev %s'
              % (cfg.business_network(network, site), fake_e, c_e.name))
    for target in cfg.network_sites(network):
        if target.id == site.id:
            continue
        next_hop, intf = _core_next(net, cfg, site, target)
        if network.vpn == 'l3':
            c.cmd('ip -6 route replace %s via %s dev %s'
                  % (cfg.business_network(network, target),
                     next_hop, intf.name))
        # underlay /48 路由由基础控制面全局安装，切片只负责业务前缀。

    for host_id in cfg.host_ids():
        cloud = net.get(cloud_name(site, host_id))
        e_mac = macs[site.abbr]['e_s1']
        if cfg.vm_netns:
            for endpoint in cfg.endpoint_ids():
                node = net.get(cfg.vm_name(site, host_id, endpoint))
                ifname = cfg.endpoint_ifname(site, host_id, endpoint, network)
                host_addr = cfg.cloud_address(network, site, host_id, endpoint)
                table_id = cfg.endpoint_table(network, host_id, endpoint)
                priority = cfg.endpoint_rule_priority(network, host_id,
                                                      endpoint)
                node.cmd('ip -6 rule add to 240a:a806:%d::/48 table %d '
                         'priority %d'
                         % (network.id, table_id, 20000 + network.id))
                if network.vpn == 'l3':
                    gateway = cfg.cloud_gateway(network, site)
                    node.cmd('ip -6 neigh replace %s lladdr %s dev %s nud '
                             'permanent' % (gateway, e_mac, ifname))
                    node.cmd('ip -6 route replace %s dev %s table %d'
                             % (cfg.business_network(network, site), ifname,
                                table_id))
                    _run_ip(node,
                            'ip -6 route replace default table %d via %s '
                            'dev %s onlink'
                            % (table_id, gateway, ifname), 'L3 默认路由')
                    node.cmd('ip -6 rule add from %s table %d priority %d'
                             % (host_addr, table_id, priority))
                else:
                    gateway_l2 = cfg.central_address(network, site)
                    node.cmd('ip -6 route replace %s dev %s table %d'
                             % (cfg.l2_network(network), ifname, table_id))
                    node.cmd('ip -6 rule add from %s table %d priority %d'
                             % (host_addr, table_id, priority))
                    node.cmd('ip -6 neigh replace %s lladdr %s dev %s nud '
                             'permanent' % (gateway_l2, e_mac, ifname))
                    _run_ip(node,
                            'ip -6 route replace default table %d via %s '
                            'dev %s onlink'
                            % (table_id, gateway_l2, ifname), 'L2 默认路由')
        else:
            cloud.cmd('ip -6 rule add to 240a:a806:%d::/48 table %d '
                      'priority %d'
                      % (network.id,
                         cfg.endpoint_table(network, host_id, 1),
                         20000 + network.id))
            if network.vpn == 'l3':
                gateway = cfg.cloud_gateway(network, site)
                for endpoint in cfg.endpoint_ids():
                    ifname = cfg.endpoint_ifname(site, host_id, endpoint,
                                                 network)
                    host_addr = cfg.cloud_address(network, site, host_id,
                                                  endpoint)
                    table_id = cfg.endpoint_table(network, host_id, endpoint)
                    priority = cfg.endpoint_rule_priority(network, host_id,
                                                          endpoint)
                    cloud.cmd('ip -6 neigh replace %s lladdr %s dev %s nud '
                              'permanent' % (gateway, e_mac, ifname))
                    cloud.cmd('ip -6 route replace %s dev %s table %d'
                              % (cfg.business_network(network, site), ifname,
                                 table_id))
                    _run_ip(cloud,
                            'ip -6 route replace default table %d via %s '
                            'dev %s onlink'
                            % (table_id, gateway, ifname), 'L3 默认路由')
                    cloud.cmd('ip -6 rule add from %s table %d priority %d'
                              % (host_addr, table_id, priority))
            else:
                gateway_l2 = cfg.central_address(network, site)
                for endpoint in cfg.endpoint_ids():
                    ifname = cfg.endpoint_ifname(site, host_id, endpoint,
                                                 network)
                    host_addr = cfg.cloud_address(network, site, host_id,
                                                  endpoint)
                    table_id = cfg.endpoint_table(network, host_id, endpoint)
                    priority = cfg.endpoint_rule_priority(network, host_id,
                                                          endpoint)
                    cloud.cmd('ip -6 route replace %s dev %s table %d'
                              % (cfg.l2_network(network), ifname, table_id))
                    cloud.cmd('ip -6 rule add from %s table %d priority %d'
                              % (host_addr, table_id, priority))
                    cloud.cmd('ip -6 neigh replace %s lladdr %s dev %s nud '
                              'permanent' % (gateway_l2, e_mac, ifname))
                    _run_ip(cloud,
                            'ip -6 route replace default table %d via %s '
                            'dev %s onlink'
                            % (table_id, gateway_l2, ifname), 'L2 默认路由')


def _del_slice_routes(net, cfg, network, site):
    c = net.get(c_name(site))
    c_e = _host_intf(c, e_name(site))
    sid = (cfg.srv6_sid(network, site) if network.vpn == 'l3'
           else cfg.l2_sid(network, site))
    c.cmd('ip -6 neigh del %s dev %s 2>/dev/null || true' % (sid, c_e.name))
    if network.vpn == 'l3':
        c.cmd('ip -6 route del %s 2>/dev/null || true'
              % cfg.business_network(network, site))
        for target in cfg.network_sites(network):
            if target.id == site.id:
                continue
            c.cmd('ip -6 route del %s 2>/dev/null || true'
                  % cfg.business_network(network, target))


# ---------------------------------------------------------------------------
# SRv6 TE waypoint（支持非切片成员站点）
# ---------------------------------------------------------------------------

def _ipv6_hex(value):
    return ipaddress.IPv6Address(str(value)).packed.hex()


def _te_targets_by_waypoint(cfg, networks):
    """返回 {waypoint_abbr: {目标站点 ID}}，只统计仍活跃的 TE 切片。"""
    result = {}
    for network in networks:
        if network.vpn != 'l3':
            continue
        if not any(path.network == int(network.id)
                   for path in cfg.te_paths):
            continue
        for site in cfg.te_waypoints(network):
            targets = result.setdefault(site.abbr, set())
            for target in cfg.network_sites(network):
                targets.add(target.id)
    return result


def _add_te_waypoint(net, cfg, network, site, names, switch_ports, macs):
    """在 waypoint E 上装本切片的 transit_sid 与缺失的 sid_fib。"""
    e = e_name(site)
    switch = net.get(e)
    e_ports = switch_ports[e]
    c_port = e_ports[c_name(site)]
    c_dmac = _host_mac(net.get(c_name(site)), e)
    e_c_mac = macs[site.abbr]['e_c']

    sid = cfg.srv6_sid(network, site)
    c = net.get(c_name(site))
    c_e = _host_intf(c, e_name(site))
    c.cmd('ip -6 neigh replace %s lladdr %s dev %s nud permanent'
          % (sid, e_c_mac, c_e.name))
    sid_hex = _ipv6_hex(sid)
    transit_table = names['tables']['transit_sid']
    existing = _dump_handles(switch, transit_table,
                             lambda text: sid_hex in text)
    entries = []
    if not existing:
        entries.append(('transit_sid', 'srv6_end',
                        ['%s/128' % sid], None))
    table = names['tables']['sid_fib']
    output = switch_cli(switch.thrift_port, ['table_dump %s' % table])
    for target in cfg.network_sites(network):
        key = str(cfg.underlay_network(target))
        if _ipv6_hex(cfg.underlay_network(target).network_address) in output:
            continue
        entries.append(('sid_fib', 'forward_sid', [key],
                        [c_port, e_c_mac, c_dmac]))
    if entries:
        _apply_entries(net, site, names, entries)


def _delete_te_waypoint(net, cfg, network, site, remaining_networks,
                        names, switch_ports, macs):
    """删除该切片在 waypoint 的 transit_sid，并清理不再需要的 sid_fib。"""
    switch = net.get(e_name(site))
    port = switch.thrift_port
    sid = cfg.srv6_sid(network, site)
    still_same = (any(int(item.id) == int(network.id)
                      for item in remaining_networks)
                  and any(int(item.network) == int(network.id)
                          and item.via == site.abbr
                          for item in cfg.te_paths))
    if not still_same:
        c = net.get(c_name(site))
        c_e = _host_intf(c, e_name(site))
        c.cmd('ip -6 neigh del %s dev %s 2>/dev/null || true'
              % (sid, c_e.name))
        sid_hex = _ipv6_hex(sid)
        table = names['tables']['transit_sid']
        handles = _dump_handles(switch, table,
                                lambda text: sid_hex in text)
        if handles:
            switch_cli(port, ['table_delete %s %d'
                              % (table, int(handle, 16))
                              for handle in handles])

    needed = _te_targets_by_waypoint(cfg, remaining_networks).get(
        site.abbr, set())
    table = names['tables']['sid_fib']
    if needed:
        needed_hex = {
            _ipv6_hex(cfg.underlay_network(target).network_address)
            for target in cfg.sites if target.id in needed
        }
        output = switch_cli(port, ['table_dump %s' % table])
        delete_handles = [
            int(handle, 16)
            for handle, block in _ENTRY_RE.findall(output)
            if not any(key in block for key in needed_hex)
        ]
    else:
        delete_handles = [
            int(handle, 16)
            for handle in _dump_handles(switch, table, lambda text: True)
        ]
    if delete_handles:
        switch_cli(port, ['table_delete %s %d' % (table, handle)
                          for handle in delete_handles])


def _cleanup_te(net, cfg, network, names, switch_ports, macs,
                remaining_networks):
    if network.vpn != 'l3':
        return
    for site in cfg.te_waypoints(network):
        try:
            _delete_te_waypoint(net, cfg, network, site,
                                remaining_networks, names,
                                switch_ports, macs)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# EVPN RouteTable 同步
# ---------------------------------------------------------------------------

def _evpn_routes_add(net, routes):
    table = getattr(net, 'evpn_routes', None)
    if table is None:
        return []
    added = []
    for route in routes.values():
        if table.advertise(route) is not None:
            added.append(route)
    if added:
        errors = validate_evpn_routes(table)
        if errors:
            for route in added:
                table.withdraw(route)
            raise HotplugError('EVPN 路由校验失败: %s' % '; '.join(errors))
    return added


def _evpn_routes_remove(net, network):
    table = getattr(net, 'evpn_routes', None)
    if table is None:
        return
    for route in [item for item in table.values()
                  if int(item.vni) == int(network.id)]:
        table.withdraw(route)


# ---------------------------------------------------------------------------
# 对外：加 / 删
# ---------------------------------------------------------------------------

def _new_slice(cfg, net_id, vpn, sites):
    network = Network(id=net_id, vpn=vpn, vlan=net_id + VLAN_OFFSET,
                      sites=tuple(sites))
    te_paths = [path for path in cfg.te_paths
                if path.network == int(net_id)]
    mini_sites = [cfg.site(abbr) for abbr in sites]
    known = {site.abbr for site in mini_sites}
    for path in te_paths:
        for abbr in (path.src, path.dst, path.via):
            if abbr not in known:
                known.add(abbr)
                mini_sites.append(cfg.site(abbr))
    mini = replace(cfg, sites=mini_sites, networks=[network],
                   te_paths=te_paths)
    return network, mini


def _cleanup(net, cfg, network, names, switch_ports, macs, routes):
    """删除该切片的全部运行时状态；容忍部分步骤未执行（回滚用）。"""
    sites = [cfg.site(abbr) for abbr in network.sites]
    for site in sites:
        try:
            _delete_slice_entries(net, cfg, site, names, network)
        except Exception:
            pass
    if network.vpn == 'l2' and cfg.l2_tunnel == 'srv6':
        for site in sites:
            try:
                _del_bum(net, network, site)
            except Exception:
                pass
    _cleanup_te(net, cfg, network, names, switch_ports, macs,
                cfg.networks)
    for site in sites:
        try:
            _del_slice_routes(net, cfg, network, site)
        except Exception:
            pass
    for site in sites:
        try:
            _del_cloud_endpoints(net, cfg, network, site)
        except Exception:
            pass


def add_slice(net, cfg: ParallelConfig, net_id, vpn, sites, names=None,
              switch_ports=None, macs=None, persistent=False):
    network = validate_slice(cfg, net_id, vpn, sites)
    _, mini = _new_slice(cfg, network.id, network.vpn, list(network.sites))
    names = names or runtime_names(cfg.p4_json)
    switch_ports = switch_ports or _port_maps(net, cfg)
    macs = macs or _site_macs(net, cfg)
    routes = build_evpn_routes(mini, net)
    site_objs = [cfg.site(abbr) for abbr in network.sites]

    added_evpn = []
    try:
        for site in site_objs:
            _add_cloud_endpoints(net, cfg, network, site)
        for site in site_objs:
            entries = _slice_entries(cfg, network, site, routes,
                                     switch_ports, macs, net)
            _apply_entries(net, site, names, entries)
        if network.vpn == 'l3':
            for site in cfg.te_waypoints(network):
                _add_te_waypoint(net, cfg, network, site, names,
                                 switch_ports, macs)
        if network.vpn == 'l2' and cfg.l2_tunnel == 'srv6':
            for site in site_objs:
                _add_bum(net, cfg, network, site, routes, names,
                         switch_ports, macs)
        for site in site_objs:
            _add_slice_routes(net, cfg, network, site, macs)
        added_evpn = _evpn_routes_add(net, routes)
    except Exception:
        if added_evpn:
            table = getattr(net, 'evpn_routes', None)
            if table is not None:
                for route in added_evpn:
                    table.withdraw(route)
        _cleanup(net, cfg, network, names, switch_ports, macs, routes)
        raise
    cfg.networks.append(network)
    if persistent:
        try:
            persist_network(cfg.path, network)
        except Exception:
            cfg.networks.remove(network)
            if added_evpn:
                table = getattr(net, 'evpn_routes', None)
                if table is not None:
                    for route in added_evpn:
                        table.withdraw(route)
            _cleanup(net, cfg, network, names, switch_ports, macs, routes)
            raise
    return network


def del_slice(net, cfg: ParallelConfig, net_id, names=None,
              switch_ports=None, macs=None):
    network = cfg.network(int(net_id))
    persistent = config_has_network(cfg.path, network.id)
    names = names or runtime_names(cfg.p4_json)
    switch_ports = switch_ports or _port_maps(net, cfg)
    macs = macs or _site_macs(net, cfg)
    _, mini = _new_slice(cfg, network.id, network.vpn, list(network.sites))
    routes = build_evpn_routes(mini, net)

    site_objs = [cfg.site(abbr) for abbr in network.sites]
    remaining = [item for item in cfg.networks
                 if item.id != network.id]
    for site in site_objs:
        _delete_slice_entries(net, cfg, site, names, network)
    if network.vpn == 'l2' and cfg.l2_tunnel == 'srv6':
        for site in site_objs:
            _del_bum(net, network, site)
    _cleanup_te(net, cfg, network, names, switch_ports, macs, remaining)
    for site in site_objs:
        _del_slice_routes(net, cfg, network, site)
    for site in site_objs:
        _del_cloud_endpoints(net, cfg, network, site)
    cfg.networks.remove(network)
    _evpn_routes_remove(net, network)
    if persistent:
        unpersist_network(cfg.path, network.id)
    return network


# ---------------------------------------------------------------------------
# 运行时 TE 路径配置
# ---------------------------------------------------------------------------

def _find_network(cfg, network_id):
    target = int(network_id)
    for item in cfg.networks:
        if int(item.id) == target:
            return item
    return None


def validate_te_path(cfg, network_id, src, dst, via):
    try:
        network_id = int(network_id)
    except (TypeError, ValueError):
        raise HotplugError('TE 网络 ID 必须是整数: %r' % (network_id,))
    if not 1 <= network_id <= MAX_SLICE_ID:
        raise HotplugError('TE 网络 ID 必须在 1-%d: %d'
                           % (MAX_SLICE_ID, network_id))
    src, dst, via = str(src), str(dst), str(via)
    known = {site.abbr for site in cfg.sites}
    for role, name in (('src', src), ('dst', dst), ('via', via)):
        if name not in known:
            raise HotplugError('TE 路径 %s 未知站点: %s' % (role, name))
    if via in (src, dst):
        raise HotplugError('TE waypoint 不能是源或目的站点: %s' % via)
    if any(int(item.network) == network_id and item.src == src
           and item.dst == dst for item in cfg.te_paths):
        raise HotplugError('切片 %d 的 TE 路径 %s -> %s 已存在'
                           % (network_id, src, dst))
    network = _find_network(cfg, network_id)
    if network is not None:
        if network.vpn != 'l3':
            raise HotplugError('切片 %d 不是 L3VPN，不能配置 TE'
                               % network_id)
        for name in (src, dst):
            if name not in network.sites:
                raise HotplugError(
                    'TE 路径站点 %s 必须是切片 %d 的成员'
                    % (name, network_id))
    return TePath(network=network_id, src=src, dst=dst, via=via)


def _replace_l3_route_action(net, cfg, network, src_site, dst_site,
                             via_site, names, switch_ports, macs):
    """Replace one remote-site l3_fib entry (srv6_encap / srv6_encap_te)."""
    e = e_name(src_site)
    switch = net.get(e)
    port = switch.thrift_port
    e_ports = switch_ports[e]
    c_port = e_ports[c_name(src_site)]
    c_dmac = _host_mac(net.get(c_name(src_site)), e)
    e_c_mac = macs[src_site.abbr]['e_c']
    prefix = str(cfg.business_network(network, dst_site))
    prefix_hex = _ipv6_hex(
        cfg.business_network(network, dst_site).network_address)
    vrf_hex = '%04x' % int(network.id)
    table = names['tables']['l3_fib']

    def match(block):
        return (re.search(r'vrf_id:\s*EXACT\s+%s\b' % vrf_hex,
                          block) is not None
                and prefix_hex in block)

    handles = _dump_handles(switch, table, match)
    if handles:
        switch_cli(port, ['table_delete %s %d' % (table, int(item, 16))
                          for item in handles])
    local_sid = cfg.srv6_sid(network, src_site)
    dst_sid = cfg.srv6_sid(network, dst_site)
    if via_site is None:
        action = 'srv6_encap'
        params = [local_sid, dst_sid, e_c_mac, c_dmac, c_port]
    else:
        action = 'srv6_encap_te'
        params = [local_sid, dst_sid, cfg.srv6_sid(network, via_site),
                  e_c_mac, c_dmac, c_port]
    _apply_entries(net, src_site, names,
                   [('l3_fib', action, [network.id, prefix], params)])


def add_te_path(net, cfg: ParallelConfig, network_id, src, dst, via,
                names=None, switch_ports=None, macs=None):
    path = validate_te_path(cfg, network_id, src, dst, via)
    network = _find_network(cfg, path.network)
    if network is not None:
        names = names or runtime_names(cfg.p4_json)
        switch_ports = switch_ports or _port_maps(net, cfg)
        macs = macs or _site_macs(net, cfg)
        src_site = cfg.site(path.src)
        dst_site = cfg.site(path.dst)
        via_site = cfg.site(path.via)
        had_via = any(int(item.network) == int(network.id)
                      and item.via == path.via for item in cfg.te_paths)
        try:
            _replace_l3_route_action(net, cfg, network, src_site, dst_site,
                                     via_site, names, switch_ports, macs)
            if not had_via:
                _add_te_waypoint(net, cfg, network, via_site, names,
                                 switch_ports, macs)
        except Exception:
            try:
                _replace_l3_route_action(net, cfg, network, src_site,
                                         dst_site, None, names,
                                         switch_ports, macs)
                if not had_via:
                    _delete_te_waypoint(net, cfg, network, via_site,
                                        cfg.networks, names,
                                        switch_ports, macs)
            except Exception:
                pass
            raise
    cfg.te_paths.append(path)
    return path


def del_te_path(net, cfg: ParallelConfig, network_id, src, dst, via=None):
    try:
        network_id = int(network_id)
    except (TypeError, ValueError):
        raise HotplugError('TE 网络 ID 必须是整数: %r' % (network_id,))
    src, dst = str(src), str(dst)
    matches = [item for item in cfg.te_paths
               if int(item.network) == network_id
               and item.src == src and item.dst == dst
               and (via is None or str(via) == item.via)]
    if not matches:
        raise HotplugError('TE 路径不存在: network=%d %s -> %s'
                           % (network_id, src, dst))
    if len(matches) > 1 and via is None:
        raise HotplugError('存在多条匹配的 TE 路径，请指定 via')
    path = matches[0]
    network = _find_network(cfg, path.network)
    if network is not None:
        names = runtime_names(cfg.p4_json)
        switch_ports = _port_maps(net, cfg)
        macs = _site_macs(net, cfg)
        src_site = cfg.site(path.src)
        dst_site = cfg.site(path.dst)
        via_site = cfg.site(path.via)
        try:
            _replace_l3_route_action(net, cfg, network, src_site, dst_site,
                                     None, names, switch_ports, macs)
            cfg.te_paths.remove(path)
            _delete_te_waypoint(net, cfg, network, via_site, cfg.networks,
                                names, switch_ports, macs)
        except Exception:
            if path not in cfg.te_paths:
                cfg.te_paths.append(path)
            try:
                _replace_l3_route_action(net, cfg, network, src_site,
                                         dst_site, via_site, names,
                                         switch_ports, macs)
            except Exception:
                pass
            raise
    else:
        cfg.te_paths.remove(path)
    return path


def list_te_paths(cfg: ParallelConfig) -> List[dict]:
    return [{'network': int(item.network), 'src': item.src,
             'dst': item.dst, 'via': item.via}
            for item in cfg.te_paths]


def list_slices(cfg: ParallelConfig) -> List[dict]:
    persistent_ids = config_network_ids(cfg.path)
    return [{'id': item.id, 'vpn': item.vpn, 'vlan': item.vlan,
             'sites': list(item.sites),
             'persistent': item.id in persistent_ids}
            for item in cfg.networks]
