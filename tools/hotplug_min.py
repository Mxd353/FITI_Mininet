#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端验证：运行时热加/删切片（L3 / L2 + BUM）。

核心实现在 :mod:`parallel.hotplug`；本脚本在已启动的 14 站 20 切片拓扑上：

1. 校验：非法 ID、重复 ID、未知站点、L2 表容量（315）会报错；
2. 热加 net 21（L3）→ ping 通 → 热删 → 不可达且表项清空；
3. 热加 net 22（L2，含 BUM）→ ping 通 → 校验 multicast group → 热删；
4. 回滚：注入一个中途失败，确认已下发的表项/接口被清理；
5. 全程后台持续 ping 已有切片 1，确认丢包率为 0；
6. 走一次 Unix socket（slice agent）的 add/del。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.bmv2 import switch_cli
from parallel.config import Network, VLAN_OFFSET, load_config
from parallel.control import _port_maps, _site_macs
from parallel.hotplug import (HotplugError, add_slice, del_slice,
                              slice_usage, validate_slice)
from parallel.p4 import runtime_names
from parallel.runtime import build_parallel_net
from parallel.slice_agent import start_slice_agent, stop_slice_agent
from parallel.topology import e_name
from parallel_slice_ctl import request as ctl_request
from verify.runner import parse_ping

BG_LOSS_RE = re.compile(r'(\d+) packets transmitted, (\d+) received, '
                        r'([\d.]+)% packet loss')


def _slice_presence(net, cfg, names, network):
    """在 bj 的 E 上数该切片残留的表项（dump 里都是十六进制）。"""
    e = net.get(e_name(cfg.site('bj')))
    tables = ['table_dump l3_fib', 'table_dump vrf_map',
              'table_dump vlan_map', 'table_dump local_sid']
    if network.vpn == 'l2':
        tables += ['table_dump l2_tunnel', 'table_dump l2_bum',
                   'table_dump l2_rep_sid']
    dump = switch_cli(e.thrift_port, tables)
    vlan_hex = '%x' % network.vlan
    prefix_hex = '240aa806%04x' % int(str(network.id), 16)
    return {
        'prefix': dump.count(prefix_hex),
        'vrf': len(re.findall(r'vrf_id:\s*EXACT\s+%04x\b' % network.id, dump)),
        'vlan': len(re.findall(r'EXACT\s+0*%s\b' % vlan_hex, dump)),
    }


def _mc_groups(net, site_abbr):
    switch = net.get('E_%s' % site_abbr)
    output = switch_cli(switch.thrift_port, ['mc_dump'])
    return sorted(int(value) for value in re.findall(r'mgrp\((\d+)\)', output))


def main(argv=None):
    parser = argparse.ArgumentParser(description='热加/删切片端到端验证')
    parser.add_argument('--config', default='configs/parallel-min.json')
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    result = {}

    # ---- 1) 纯校验（不需要拓扑） ------------------------------------
    def _expect_error(func):
        try:
            func()
        except HotplugError as exc:
            return str(exc)
        return None

    result['validation'] = {
        'id_out_of_range': _expect_error(
            lambda: validate_slice(cfg, 0, 'l3', ['bj'])),
        'duplicate_id': _expect_error(
            lambda: validate_slice(cfg, 1, 'l3', ['bj'])),
        'unknown_site': _expect_error(
            lambda: validate_slice(cfg, 21, 'l3', ['nope'])),
        'empty_sites': _expect_error(
            lambda: validate_slice(cfg, 21, 'l3', [])),
        'bad_vpn': _expect_error(
            lambda: validate_slice(cfg, 21, 'l4', ['bj'])),
    }
    # L2 表容量：l2_rep_sid 4096，每切片（14 站）占 13 条 → 最多 315
    from dataclasses import replace
    all_sites = tuple(site.abbr for site in cfg.sites)
    fake = replace(cfg, networks=[
        Network(id=i, vpn='l2', vlan=i + VLAN_OFFSET, sites=all_sites)
        for i in range(1, 316)])
    result['validation']['l2_capacity_316'] = _expect_error(
        lambda: validate_slice(fake, 316, 'l2', list(all_sites)))
    result['usage_20_slices'] = slice_usage(cfg)

    # ---- 2) 启动拓扑 -------------------------------------------------
    net = build_parallel_net(cfg)
    bj = net.get(cfg.endpoint_node(cfg.site('bj'), 1, 1))
    try:
        names = runtime_names(cfg.p4_json)
        switch_ports = _port_maps(net, cfg)
        macs = _site_macs(net, cfg)

        def ping(src, dst):
            out = bj.cmd('ping6 -c 3 -W 2 -I %s %s' % (src, dst))
            return parse_ping(out)

        n1 = cfg.network(1)
        src1 = cfg.cloud_address(n1, cfg.site('bj'), 1, 1)
        dst1 = cfg.cloud_address(n1, cfg.site('sh'), 1, 1)
        result['baseline_slice1'] = ping(src1, dst1)[0]

        # 后台持续 ping 已有切片 1（覆盖所有 add/del 操作）
        bj.cmd('rm -f /tmp/bg_ping.log; nohup ping6 -i 0.2 -I %s %s '
               '> /tmp/bg_ping.log 2>&1 &' % (src1, dst1))
        time.sleep(1.0)

        # ---- 3) L3 热加/删 -------------------------------------------
        t0 = time.time()
        add_slice(net, cfg, 21, 'l3', ['bj', 'sh'], names, switch_ports,
                  macs)
        result['l3_add_seconds'] = round(time.time() - t0, 2)
        time.sleep(2.0)  # 等 DAD
        n21 = cfg.network(21)
        src21 = cfg.cloud_address(n21, cfg.site('bj'), 1, 1)
        dst21 = cfg.cloud_address(n21, cfg.site('sh'), 1, 1)
        result['l3_ping_after_add'] = ping(src21, dst21)[0]
        result['l3_entries_after_add'] = _slice_presence(
            net, cfg, names, n21)

        t0 = time.time()
        del_slice(net, cfg, 21, names, switch_ports, macs)
        result['l3_del_seconds'] = round(time.time() - t0, 2)
        result['l3_ping_after_del'] = ping(src1, dst21)[0]
        result['l3_entries_after_del'] = _slice_presence(
            net, cfg, names, n21)

        # ---- 4) L2 热加/删（含 BUM） ---------------------------------
        groups_before = _mc_groups(net, cfg.site('bj').abbr)
        t0 = time.time()
        add_slice(net, cfg, 22, 'l2', ['bj', 'sh'], names, switch_ports,
                  macs)
        result['l2_add_seconds'] = round(time.time() - t0, 2)
        time.sleep(2.0)
        n22 = cfg.network(22)
        src22 = cfg.cloud_address(n22, cfg.site('bj'), 1, 1)
        dst22 = cfg.cloud_address(n22, cfg.site('sh'), 1, 1)
        result['l2_ping_after_add'] = ping(src22, dst22)[0]
        result['l2_entries_after_add'] = _slice_presence(
            net, cfg, names, n22)
        groups_after_add = _mc_groups(net, cfg.site('bj').abbr)
        result['l2_bum_group_added'] = (22 + VLAN_OFFSET) * 2 in groups_after_add

        t0 = time.time()
        del_slice(net, cfg, 22, names, switch_ports, macs)
        result['l2_del_seconds'] = round(time.time() - t0, 2)
        result['l2_ping_after_del'] = ping(src1, dst22)[0]
        result['l2_entries_after_del'] = _slice_presence(
            net, cfg, names, n22)
        groups_after_del = _mc_groups(net, cfg.site('bj').abbr)
        result['l2_bum_group_removed'] = (22 + VLAN_OFFSET) * 2 not in groups_after_del
        result['mc_groups_stable'] = groups_before == groups_after_del

        # ---- 5) 回滚：注入中途失败 -----------------------------------
        import parallel.hotplug as hotplug_mod
        original_bum = hotplug_mod._add_bum

        def failing_bum(*_args, **_kwargs):
            raise RuntimeError('injected failure for rollback test')

        hotplug_mod._add_bum = failing_bum
        try:
            try:
                add_slice(net, cfg, 23, 'l2', ['bj', 'sh'], names,
                          switch_ports, macs)
                result['rollback_raised'] = False
            except RuntimeError:
                result['rollback_raised'] = True
        finally:
            hotplug_mod._add_bum = original_bum
        result['rollback_slice_listed'] = any(
            item.id == 23 for item in cfg.networks)
        n23 = Network(id=23, vpn='l2', vlan=23 + VLAN_OFFSET, sites=('bj', 'sh'))
        result['rollback_entries_left'] = _slice_presence(
            net, cfg, names, n23)
        result['rollback_addrs_left'] = bj.cmd(
            'ip -6 addr show | grep -c 240a:a806:23').strip()

        # ---- 6) slice agent（Unix socket） ---------------------------
        agent = start_slice_agent(net, cfg, '/tmp/parallel_slice_test.sock')
        try:
            resp = ctl_request('/tmp/parallel_slice_test.sock',
                               {'cmd': 'add', 'id': 24, 'vpn': 'l3',
                                'sites': ['bj', 'sh']})
            result['agent_add_ok'] = bool(resp.get('ok'))
            result['agent_evpn_routes_after_add'] = sum(
                1 for route in net.evpn_routes.values()
                if route.vni == 24)
            resp = ctl_request('/tmp/parallel_slice_test.sock',
                               {'cmd': 'list'})
            result['agent_list_has_24'] = any(
                item['id'] == 24 for item in resp.get('result', {}).get(
                    'slices', []))
            resp = ctl_request('/tmp/parallel_slice_test.sock',
                               {'cmd': 'del', 'id': 24})
            result['agent_del_ok'] = bool(resp.get('ok'))
            result['agent_evpn_routes_after_del'] = sum(
                1 for route in net.evpn_routes.values()
                if route.vni == 24)
        finally:
            stop_slice_agent(agent)

        # ---- 7) 收尾：停后台 ping、统计丢包 ---------------------------
        bj.cmd('pkill -INT -f "ping6 -i 0.2" || true')
        time.sleep(1.0)
        output = bj.cmd('cat /tmp/bg_ping.log')
        match = BG_LOSS_RE.search(output)
        result['background_slice1'] = (
            {'sent': int(match.group(1)), 'received': int(match.group(2)),
             'loss_percent': float(match.group(3))}
            if match else {'raw': output.strip()[-300:]})
        result['slice1_after_all'] = ping(src1, dst1)[0]
    finally:
        bj.cmd('pkill -INT -f "ping6 -i 0.2" || true')
        net.stop()

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
