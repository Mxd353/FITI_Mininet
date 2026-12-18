#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小验证：不重启拓扑，热添加/删除一个 L3 切片。

验证目标：
  1. 热加一个 L3 切片（默认 net 21，站点 bj/sh）后，跨站点 ping 通；
  2. 热删后 ping 不通，E 表项/云主机规则/接口清理干净；
  3. 整个过程后台持续 ping 已有切片（net 1），丢包率为 0。

只覆盖 L3VPN，只用于证明“热配置”可行；完整版（L2/BUM/回滚/持久化）
见 tools/ 下的正式实现。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.bmv2 import switch_cli
from parallel.config import Network, load_config
from parallel.control import (_action_name, _cmd, _core_next, _host_intf,
                              _host_mac, _port_maps, _run_ip, _set_addr,
                              _site_macs)
from parallel.evpn import build_evpn_routes
from parallel.p4 import runtime_names
from parallel.runtime import build_parallel_net
from parallel.topology import c_name, cloud_name, e_name, s1_name
from verify.runner import parse_ping

BG_LOSS_RE = re.compile(r'(\d+) packets transmitted, (\d+) received, '
                        r'([\d.]+)% packet loss')


def _slice_cfg(cfg, net_id, sites):
    network = Network(id=net_id, vpn='l3', vlan=net_id + 3500,
                      sites=tuple(sites))
    mini = replace(cfg, sites=[cfg.site(a) for a in sites],
                   networks=[network], te_paths=[])
    return network, mini


# ---------------------------------------------------------------------------
# E 表项
# ---------------------------------------------------------------------------

def _slice_e_entries(net, cfg, network, site, routes, switch_ports, macs):
    """Build the per-slice L3 entries for one site PE (same as static install)."""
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
            entries.append(('l3_fib', 'srv6_encap',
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


def _apply_entries(net, site, names, entries):
    switch = net.get(e_name(site))
    cmds = [_cmd(names['tables'][t], _action_name(names, t, a), keys, params)
            for t, a, keys, params in entries]
    switch_cli(switch.thrift_port, cmds)


_ENTRY_RE = re.compile(r'Dumping entry (0x[0-9a-fA-F]+)\n(.*?)(?=\nDumping entry |\Z)',
                       re.S)


def _delete_slice_entries(net, site, names, network):
    """按 entry handle 删除该切片在 E 上的表项（simple_switch_CLI 只能按 handle 删）。"""
    switch = net.get(e_name(site))
    vlan = network.vlan
    vrf = '%04x' % network.id
    # 地址段里的网络号按十进制文本写进 IPv6 组，dump 是十六进制
    prefix_hex = '240aa806%04x' % int(str(network.id), 16)
    matchers = {
        'vlan_map': lambda text: bool(
            re.search(r':\s*EXACT\s+0?%x\b' % vlan, text)),
        'vrf_map': lambda text: prefix_hex in text,
        'l3_fib': lambda text: bool(
            re.search(r'vrf_id:\s*EXACT\s+%s\b' % vrf, text)),
        'local_sid': lambda text: ('%04x/128' % network.id) in text,
    }
    for table, match in matchers.items():
        output = switch_cli(switch.thrift_port,
                            ['table_dump %s' % names['tables'][table]])
        handles = []
        for handle, block in _ENTRY_RE.findall(output):
            if match(block):
                handles.append(handle)
        if handles:
            # CLI 里 entry handle 只接受十进制
            switch_cli(switch.thrift_port,
                       ['table_delete %s %d'
                        % (names['tables'][table], int(h, 16))
                        for h in handles])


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
            cloud.cmd('ip link del %s 2>/dev/null || true' % ep)
            _run_ip(cloud, 'ip link add %s type veth peer name %s'
                    % (ep, tap), '创建端点 veth')
            _run_ip(cloud, 'ip link set dev %s master %s' % (tap, bridge),
                    '端点接入宿主机桥')
            _run_ip(cloud, 'bridge vlan add dev %s vid %d pvid untagged'
                    % (tap, network.vlan), '配置 tap 的 VLAN')
            cloud.cmd('bridge vlan del dev %s vid 1 2>/dev/null || true' % tap)
            cloud.cmd('sysctl -qw net.ipv6.conf.%s.disable_ipv6=1' % tap)
            _run_ip(cloud, 'ip link set dev %s up' % tap, '启用 tap')
            _run_ip(cloud, 'ip link set dev %s address %s mtu %d'
                    % (ep, mac, cfg.endpoint_mtu), '配置端点 MAC/MTU')
            _run_ip(cloud, 'ip link set dev %s up' % ep, '启用端点')
            _set_addr(cloud, ep,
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


def _add_slice_routes(net, cfg, network, site, macs):
    """C 路由器 + 云主机的路由/规则（只加这一个切片）。"""
    c = net.get(c_name(site))
    c_e = _host_intf(c, e_name(site))
    fake_e = 'fd00:0:%d:1::2' % site.id
    fake_mac = macs[site.abbr]['e_c']
    c.cmd('ip -6 neigh replace %s lladdr %s dev %s nud permanent'
          % (cfg.srv6_sid(network, site), fake_mac, c_e.name))
    c.cmd('ip -6 route replace %s via %s dev %s'
          % (cfg.business_network(network, site), fake_e, c_e.name))
    for target in cfg.network_sites(network):
        if target.id == site.id:
            continue
        next_hop, intf = _core_next(net, cfg, site, target)
        c.cmd('ip -6 route replace %s via %s dev %s'
              % (cfg.business_network(network, target), next_hop, intf.name))
        c.cmd('ip -6 route replace %s via %s dev %s'
              % (cfg.underlay_network(target), next_hop, intf.name))

    for host_id in cfg.host_ids():
        cloud = net.get(cloud_name(site, host_id))
        gateway = cfg.cloud_gateway(network, site)
        e_mac = macs[site.abbr]['e_s1']
        cloud.cmd('ip -6 rule add to 240a:a806:%d::/48 table %d priority %d'
                  % (network.id, cfg.endpoint_table(network, host_id, 1),
                     20000 + network.id))
        for endpoint in cfg.endpoint_ids():
            ifname = cfg.endpoint_ifname(site, host_id, endpoint, network)
            host_addr = cfg.cloud_address(network, site, host_id, endpoint)
            table_id = cfg.endpoint_table(network, host_id, endpoint)
            priority = cfg.endpoint_rule_priority(network, host_id, endpoint)
            cloud.cmd('ip -6 neigh replace %s lladdr %s dev %s nud permanent'
                      % (gateway, e_mac, ifname))
            cloud.cmd('ip -6 route replace %s dev %s table %d'
                      % (cfg.business_network(network, site), ifname,
                         table_id))
            _run_ip(cloud,
                    'ip -6 route replace default table %d via %s dev %s '
                    'onlink' % (table_id, gateway, ifname), 'L3 默认路由')
            cloud.cmd('ip -6 rule add from %s table %d priority %d'
                      % (host_addr, table_id, priority))


def _slice_presence(net, cfg, names, network):
    """在 bj 的 E 上数该切片残留的表项（换十六进制形式匹配 table_dump）。"""
    e = net.get(e_name(cfg.site('bj')))
    dump = switch_cli(e.thrift_port, [
        'table_dump l3_fib', 'table_dump vrf_map',
        'table_dump vlan_map', 'table_dump local_sid'])
    sid_hex = ipaddress.IPv6Address(
        cfg.srv6_sid(network, cfg.site('bj'))).exploded.replace(':', '')
    # 地址里的网络号是十六进制写法：ID=21 → 组值 0x21 → dump 里是 0021
    prefix_hex = '240aa806%04x' % int(str(network.id), 16)
    vlan_hex = '%x' % network.vlan
    return {
        'prefix': dump.count(prefix_hex),
        'vrf': len(re.findall(r'vrf_id:\s*EXACT\s+%04x\b' % network.id, dump)),
        'sid': dump.count(sid_hex),
        'vlan': len(re.findall(r'EXACT\s+0?%s\b' % vlan_hex, dump)),
    }


# ---------------------------------------------------------------------------
# 对外：加/删切片
# ---------------------------------------------------------------------------

def add_l3_slice(net, cfg, net_id, sites, names=None, switch_ports=None,
                 macs=None):
    if any(item.id == net_id for item in cfg.networks):
        raise RuntimeError('切片 %d 已存在' % net_id)
    if not (1 <= net_id <= 400):
        raise RuntimeError('切片 ID 必须在 1-400')
    for abbr in sites:
        if abbr not in {site.abbr for site in cfg.sites}:
            raise RuntimeError('未知站点: %s' % abbr)

    network, mini = _slice_cfg(cfg, net_id, sites)
    names = names or runtime_names(cfg.p4_json)
    switch_ports = switch_ports or _port_maps(net, cfg)
    macs = macs or _site_macs(net, cfg)
    routes = build_evpn_routes(mini, net)
    site_objs = [cfg.site(abbr) for abbr in sites]

    for site in site_objs:
        _add_cloud_endpoints(net, cfg, network, site)
    for site in site_objs:
        entries = _slice_e_entries(net, cfg, network, site, routes,
                                   switch_ports, macs)
        _apply_entries(net, site, names, entries)
    for site in site_objs:
        _add_slice_routes(net, cfg, network, site, macs)
    cfg.networks.append(network)
    return network


def del_l3_slice(net, cfg, net_id, names=None):
    network = cfg.network(net_id)
    names = names or runtime_names(cfg.p4_json)
    site_objs = cfg.network_sites(network)

    for site in site_objs:
        _delete_slice_entries(net, site, names, network)

    for site in site_objs:
        c = net.get(c_name(site))
        c_e = _host_intf(c, e_name(site))
        c.cmd('ip -6 neigh del %s dev %s 2>/dev/null || true'
              % (cfg.srv6_sid(network, site), c_e.name))
        c.cmd('ip -6 route del %s 2>/dev/null || true'
              % cfg.business_network(network, site))
        for target in cfg.network_sites(network):
            if target.id == site.id:
                continue
            c.cmd('ip -6 route del %s 2>/dev/null || true'
                  % cfg.business_network(network, target))

    for site in site_objs:
        for host_id in cfg.host_ids():
            cloud = net.get(cloud_name(site, host_id))
            cloud.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                      % (20000 + network.id))
            for endpoint in cfg.endpoint_ids():
                cloud.cmd('ip -6 rule del priority %d 2>/dev/null || true'
                          % cfg.endpoint_rule_priority(network, host_id,
                                                       endpoint))
            for endpoint in cfg.endpoint_ids():
                ep = cfg.endpoint_ifname(site, host_id, endpoint, network)
                cloud.cmd('ip link del %s 2>/dev/null || true' % ep)
            cloud.cmd('ip link del %s 2>/dev/null || true'
                      % cfg.vxlan_ifname(site, host_id, network))
            if host_id == 1:
                parent = _host_intf(cloud, s1_name(site))
                cloud.cmd('bridge vlan del dev %s vid %d 2>/dev/null || true'
                          % (parent.name, network.vlan))
    cfg.networks.remove(network)
    return network


# ---------------------------------------------------------------------------
# 验证流程
# ---------------------------------------------------------------------------

def _bg_loss(text):
    match = BG_LOSS_RE.search(text)
    if not match:
        return None
    sent, received, loss = match.groups()
    return {'sent': int(sent), 'received': int(received),
            'loss_percent': float(loss)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='热加/删 L3 切片最小验证')
    parser.add_argument('--config', default='configs/parallel-min.json')
    parser.add_argument('--slice-id', type=int, default=21)
    parser.add_argument('--sites', default='bj,sh')
    parser.add_argument('--keep', action='store_true',
                        help='验证完保留拓扑（默认 stop）')
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    sites = [item.strip() for item in args.sites.split(',') if item.strip()]
    net = build_parallel_net(cfg)
    result = {'slice_id': args.slice_id, 'sites': sites}
    bj = net.get('cl_bj_1')
    try:
        names = runtime_names(cfg.p4_json)
        switch_ports = _port_maps(net, cfg)
        macs = _site_macs(net, cfg)

        def ping(src, dst, key=None):
            out = bj.cmd('ping6 -c 3 -W 2 -I %s %s' % (src, dst))
            loss, received = parse_ping(out)
            if loss is None and key:
                result[key + '_raw'] = out.strip()[-400:]
            return loss, received

        n1 = cfg.network(1)
        src1 = cfg.cloud_address(n1, cfg.site('bj'), 1, 1)
        dst1 = cfg.cloud_address(n1, cfg.site('sh'), 1, 1)
        result['baseline_slice1'] = ping(src1, dst1)[0]

        # 后台持续 ping 已有切片（net 1），覆盖 add/del 全程
        bj.cmd('rm -f /tmp/bg_ping.log; nohup ping6 -i 0.2 -I %s %s '
               '> /tmp/bg_ping.log 2>&1 &' % (src1, dst1))
        time.sleep(1.0)

        started = time.time()
        add_l3_slice(net, cfg, args.slice_id, sites, names, switch_ports,
                     macs)
        result['add_seconds'] = round(time.time() - started, 2)

        n21 = cfg.network(args.slice_id)
        src21 = cfg.cloud_address(n21, cfg.site('bj'), 1, 1)
        dst21 = cfg.cloud_address(n21, cfg.site('sh'), 1, 1)
        # 新地址要做 DAD，等它从 tentative 变成 normal
        time.sleep(2.0)
        result['slice21_after_add'] = ping(src21, dst21, 'slice21_after_add')[0]
        result['slice1_after_add'] = ping(src1, dst1)[0]
        result['entries_after_add'] = _slice_presence(net, cfg, names, n21)

        started = time.time()
        del_l3_slice(net, cfg, args.slice_id, names)
        result['del_seconds'] = round(time.time() - started, 2)

        # 源地址已被删除，改用仍存在的切片 1 源地址探测切片 21 的目的地
        result['slice21_after_del'] = ping(src1, dst21, 'slice21_after_del')[0]
        result['slice21_addrs_after_del'] = bj.cmd(
            'ip -6 addr show | grep -c 240a:a806:21')

        # 残留检查：E 表项里不应再有切片 21 的键
        result['entries_after_del'] = _slice_presence(net, cfg, names, n21)

        bj.cmd('pkill -INT -f "ping6 -i 0.2" || true')
        time.sleep(1.0)
        output = bj.cmd('cat /tmp/bg_ping.log')
        result['background_slice1'] = _bg_loss(output)
        if result['background_slice1'] is None:
            result['background_raw'] = output.strip()[-400:]
        result['slice1_after_del'] = ping(src1, dst1)[0]
    finally:
        bj.cmd('pkill -f "ping6 -i 0.2" || true')
        if not args.keep:
            net.stop()

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
