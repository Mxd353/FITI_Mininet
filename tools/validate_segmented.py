#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证分段原子化遥测：已知时延/丢包注入、组合 RTT、TE 变更和缓存失效。

在 14 站点 min 拓扑上，对切片 1 bj -> sh（TE via zhz）的 Pingmesh 报文
在关键接口做逐包时间戳抓包：
  - 将一次往返探测拆成接入段、PE ingress->egress 段、核心 C 段、
    waypoint 段和目的接入段；
  - 用 tc netem 在 C_bj -> C_tjn 注入 50ms 延迟/100% 丢包，检查归因；
  - 用分段结果组合 RTT 并与直接 ping 对比；
  - 修改 TE 路径后检查旧路径缓存失效；
  - 用路径覆盖模型比较“每对都探测”和“段复用补测”的探测数量。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.config import load_config
from parallel.ovs import intf_to
from parallel.runtime import build_parallel_net
from verify.runner import wait_for_ready

PING_REPLY_RE = re.compile(r'icmp_seq=(\d+).*?time=([0-9.]+) ms')


# ---------------------------------------------------------------------------
# pcap 解析
# ---------------------------------------------------------------------------

def _parse_ipv6(data, start):
    if len(data) < start + 40:
        return None
    payload_len = struct.unpack('!H', data[start + 4:start + 6])[0]
    next_hdr = data[start + 6]
    src = ipaddress.IPv6Address(data[start + 8:start + 24])
    dst = ipaddress.IPv6Address(data[start + 24:start + 40])
    pos = start + 40
    end = len(data)
    if payload_len:
        end = min(end, pos + payload_len)
    srh = None
    nh = next_hdr
    while nh in (0, 43, 60):
        if pos + 8 > len(data):
            break
        nxt = data[pos]
        hdr_ext_len = data[pos + 1]
        total = (hdr_ext_len + 1) * 8
        if nh == 43 and pos + 8 <= len(data):
            segleft = data[pos + 3]
            last_entry = data[pos + 4]
            segments = []
            cursor = pos + 8
            while cursor + 16 <= pos + total and cursor + 16 <= len(data):
                segments.append(ipaddress.IPv6Address(
                    data[cursor:cursor + 16]))
                cursor += 16
            srh = {'segmentsLeft': segleft, 'lastEntry': last_entry,
                   'segments': segments}
        pos += total
        nh = nxt
    return {'src': src, 'dst': dst, 'next': nh,
            'payload_start': pos, 'payload_end': end, 'srh': srh}


def _parse_icmpv6(data, start):
    if len(data) < start + 8:
        return None
    return {
        'type': data[start],
        'code': data[start + 1],
        'ident': struct.unpack('!H', data[start + 4:start + 6])[0],
        'seq': struct.unpack('!H', data[start + 6:start + 8])[0],
    }


def parse_frame(data):
    if len(data) < 14:
        return None
    etype = struct.unpack('!H', data[12:14])[0]
    off = 14
    vlan = None
    while etype in (0x8100, 0x88a8):
        if len(data) < off + 4:
            return None
        tci, etype = struct.unpack('!HH', data[off:off + 4])
        vlan = tci & 0x0fff
        off += 4
    if etype != 0x86dd:
        return None
    outer = _parse_ipv6(data, off)
    if outer is None:
        return None
    inner = None
    icmp = None
    if outer['next'] == 41:
        inner = _parse_ipv6(data, outer['payload_start'])
    elif outer['next'] == 58:
        inner = outer
        icmp = _parse_icmpv6(data, outer['payload_start'])
    if inner is not None and icmp is None and inner['next'] == 58:
        icmp = _parse_icmpv6(data, inner['payload_start'])
    if inner is None:
        return None
    srh = outer['srh']
    if srh is not None:
        srh = {
            'segmentsLeft': srh['segmentsLeft'],
            'lastEntry': srh['lastEntry'],
            'segments': [str(item) for item in srh['segments']],
        }
    return {
        'vlan': vlan,
        'outer_src': str(outer['src']),
        'outer_dst': str(outer['dst']),
        'srh': srh,
        'inner_src': str(inner['src']),
        'inner_dst': str(inner['dst']),
        'icmp': icmp,
    }


def read_pcap(path):
    try:
        raw = open(path, 'rb').read()
    except OSError:
        return []
    if len(raw) < 24:
        return []
    magic = raw[:4]
    formats = {
        b'\xd4\xc3\xb2\xa1': ('<', 1000000),
        b'\xa1\xb2\xc3\xd4': ('>', 1000000),
        b'\x4d\x3c\xb2\xa1': ('<', 1000000000),
        b'\xa1\xb2\x3c\x4d': ('>', 1000000000),
    }
    if magic not in formats:
        return []
    endian, scale = formats[magic]
    records = []
    offset = 24
    while offset + 16 <= len(raw):
        sec, frac, incl, _orig = struct.unpack(
            endian + 'IIII', raw[offset:offset + 16])
        offset += 16
        packet = raw[offset:offset + incl]
        offset += incl
        parsed = parse_frame(packet)
        if parsed is None:
            continue
        parsed['ts'] = sec + frac / float(scale)
        records.append(parsed)
    return records


# ---------------------------------------------------------------------------
# 抓包会话
# ---------------------------------------------------------------------------

class CaptureSession:
    def __init__(self, directory):
        self.directory = os.path.abspath(directory)
        os.makedirs(self.directory, exist_ok=True)
        self.root_procs = {}
        self.node_pids = {}
        self.paths = {}

    def add_root(self, key, iface):
        path = os.path.join(self.directory, '%s.pcap' % key)
        self.paths[key] = path
        if os.path.exists(path):
            os.unlink(path)
        proc = subprocess.Popen(
            ['tcpdump', '-i', iface, '-U', '-s', '0', '-w', path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.root_procs[key] = proc

    def add_node(self, key, node, iface):
        path = os.path.join(self.directory, '%s.pcap' % key)
        pidpath = os.path.join(self.directory, '%s.pid' % key)
        self.paths[key] = path
        node.cmd("rm -f %s %s; nohup tcpdump -i %s -U -s 0 -w %s "
                 "</dev/null >/dev/null 2>&1 & echo $! > %s"
                 % (path, pidpath, iface, path, pidpath))
        self.node_pids[key] = (node, pidpath)

    def start(self):
        time.sleep(0.5)

    def stop(self):
        for proc in self.root_procs.values():
            try:
                proc.terminate()
            except OSError:
                pass
        for key, (node, pidpath) in self.node_pids.items():
            try:
                node.cmd('kill -TERM $(cat %s) 2>/dev/null || true' % pidpath)
            except Exception:
                pass
        time.sleep(0.4)
        for proc in self.root_procs.values():
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        for key, (node, pidpath) in self.node_pids.items():
            node.cmd('rm -f %s' % pidpath)

    def load(self):
        return {key: read_pcap(path) for key, path in self.paths.items()}


# ---------------------------------------------------------------------------
# 片段定义（切片 1，bj -> sh，TE via zhz）
# ---------------------------------------------------------------------------

def _icmp_is(record, icmp_type, src, dst, seq):
    icmp = record.get('icmp') or {}
    return (record.get('inner_src') == src
            and record.get('inner_dst') == dst
            and icmp.get('type') == icmp_type
            and int(icmp.get('seq', -1)) == int(seq))


def _outer_is(record, sa, dst, segleft, icmp_type, src, target, seq):
    return (record.get('srh') is not None
            and record.get('outer_src') == sa
            and record.get('outer_dst') == dst
            and int(record['srh']['segmentsLeft']) == segleft
            and _icmp_is(record, icmp_type, src, target, seq))


def build_events(captures, cfg, net, seq):
    network = cfg.network(1)
    bj = cfg.site('bj')
    sh = cfg.site('sh')
    zhz = cfg.site('zhz')
    src_addr = cfg.cloud_address(network, bj, 1, 1)
    dst_addr = cfg.cloud_address(network, sh, 1, 1)
    s_bj = cfg.srv6_sid(network, bj)
    s_sh = cfg.srv6_sid(network, sh)
    s_zhz = cfg.srv6_sid(network, zhz)

    def find(key, predicate):
        for rec in captures.get(key, []):
            if predicate(rec):
                return rec['ts']
        return None

    def req_inner(key):
        return lambda r: _icmp_is(r, 128, src_addr, dst_addr, seq)

    def rep_inner(key):
        return lambda r: _icmp_is(r, 129, dst_addr, src_addr, seq)

    def req_pre(rec):
        return _outer_is(rec, s_bj, s_zhz, 1, 128,
                         src_addr, dst_addr, seq)

    def req_post(rec):
        return _outer_is(rec, s_bj, s_sh, 0, 128,
                         src_addr, dst_addr, seq)

    def rep_outer(rec):
        return _outer_is(rec, s_sh, s_bj, 0, 129,
                         dst_addr, src_addr, seq)

    forward = [
        ('src_tx', find('h_bj', req_inner('h_bj'))),
        ('e_bj_access_in', find('e_bj_s1', req_inner('e_bj_s1'))),
        ('e_bj_core_out', find('e_bj_c', req_pre)),
        ('e_zhz_core_in', find('e_zhz_c', req_pre)),
        ('e_zhz_core_out', find('e_zhz_c', req_post)),
        ('c_bj_in', find('c_bj_zhz', req_post)),
        ('c_tjn_in', find('c_tjn_bj', req_post)),
        ('c_jnn_in', find('c_jnn_tjn', req_post)),
        ('c_sh_in', find('c_sh_jnn', req_post)),
        ('e_sh_core_in', find('e_sh_c', req_post)),
        ('e_sh_access_out', find('e_sh_s1', req_inner('e_sh_s1'))),
        ('dst_rx', find('h_sh', req_inner('h_sh'))),
    ]
    forward_names = [
        'src_access', 'src_pe_line', 'core:E_bj->E_zhz',
        'waypoint:E_zhz', 'core:E_zhz->C_bj', 'core:C_bj->C_tjn',
        'core:C_tjn->C_jnn', 'core:C_jnn->C_sh', 'core:C_sh->E_sh',
        'dst_pe_line', 'dst_access',
    ]
    reply = [
        ('dst_tx', find('h_sh', rep_inner('h_sh'))),
        ('e_sh_s1_in', find('e_sh_s1', rep_inner('e_sh_s1'))),
        ('e_sh_core_out', find('e_sh_c', rep_outer)),
        ('c_jnn_in_rev', find('c_jnn_sh', rep_outer)),
        ('c_tjn_in_rev', find('c_tjn_jnn', rep_outer)),
        ('c_bj_in_rev', find('c_bj_tjn', rep_outer)),
        ('e_bj_core_in', find('e_bj_c', rep_outer)),
        ('e_bj_access_out', find('e_bj_s1', rep_inner('e_bj_s1'))),
        ('src_rx', find('h_bj', rep_inner('h_bj'))),
    ]
    reply_names = [
        'dst_access_rev', 'dst_pe_line_rev', 'core:E_sh->C_jnn',
        'core:C_jnn->C_tjn', 'core:C_tjn->C_bj', 'core:C_bj->E_bj',
        'src_pe_line_rev', 'src_access_rev',
    ]
    events = {}
    for name, ts in forward + reply:
        events[name] = ts
    return events, forward, reply, forward_names, reply_names


def compute_segments(events, forward, reply, forward_names, reply_names):
    segments = {}
    missing = []

    def add_chain(boundaries, names):
        for index, name in enumerate(names):
            left_name, left = boundaries[index]
            right_name, right = boundaries[index + 1]
            if left is None or right is None:
                missing.append(name)
                continue
            segments[name] = (right - left) * 1000.0

    add_chain(forward, forward_names)
    # target host processing: dst_rx -> dst_tx
    if events.get('dst_rx') is not None and events.get('dst_tx') is not None:
        segments['dst_host_processing'] = (
            events['dst_tx'] - events['dst_rx']) * 1000.0
    else:
        missing.append('dst_host_processing')
    add_chain(reply, reply_names)
    # forward/reply boundaries include names; build segment names for boundaries
    return segments, missing


def compose_rtt(segments):
    if not segments:
        return None
    return sum(segments.values())


def direct_ping(net, node, src, dst, count=5, interval=0.2, timeout=1):
    output = net.get(node).cmd(
        'ping6 -c %d -i %.2f -W %.2f -I %s %s'
        % (count, interval, timeout, src, dst))
    per_seq = {}
    for seq, rtt in PING_REPLY_RE.findall(output):
        per_seq[int(seq)] = float(rtt)
    return output, per_seq


def _netem_delay(node, iface, delay='50ms'):
    node.cmd('tc qdisc replace dev %s root netem delay %s' % (iface, delay))


def _netem_loss(node, iface, loss='100%'):
    node.cmd('tc qdisc replace dev %s root netem loss %s' % (iface, loss))


def _netem_clear(node, iface):
    node.cmd('tc qdisc del dev %s root 2>/dev/null || true' % iface)


def _capture_topology(net, cfg, directory):
    n1 = cfg.network(1)
    bj = cfg.site('bj')
    sh = cfg.site('sh')
    session = CaptureSession(directory)
    captures = [
        ('h_bj', 'node', net.get(cfg.endpoint_node(bj, 1, 1)),
         cfg.endpoint_ifname(bj, 1, 1, n1)),
        ('e_bj_s1', 'root', None, intf_to(net.get('E_bj'), 'S1_bj').name),
        ('e_bj_c', 'root', None, intf_to(net.get('E_bj'), 'C_bj').name),
        ('e_zhz_c', 'root', None, intf_to(net.get('E_zhz'), 'C_zhz').name),
        ('c_bj_zhz', 'node', net.get('C_bj'),
         intf_to(net.get('C_bj'), 'C_zhz').name),
        ('c_tjn_bj', 'node', net.get('C_tjn'),
         intf_to(net.get('C_tjn'), 'C_bj').name),
        ('c_jnn_tjn', 'node', net.get('C_jnn'),
         intf_to(net.get('C_jnn'), 'C_tjn').name),
        ('c_sh_jnn', 'node', net.get('C_sh'),
         intf_to(net.get('C_sh'), 'C_jnn').name),
        ('e_sh_c', 'root', None, intf_to(net.get('E_sh'), 'C_sh').name),
        ('e_sh_s1', 'root', None, intf_to(net.get('E_sh'), 'S1_sh').name),
        ('h_sh', 'node', net.get(cfg.endpoint_node(sh, 1, 1)),
         cfg.endpoint_ifname(sh, 1, 1, n1)),
        ('c_jnn_sh', 'node', net.get('C_jnn'),
         intf_to(net.get('C_jnn'), 'C_sh').name),
        ('c_tjn_jnn', 'node', net.get('C_tjn'),
         intf_to(net.get('C_tjn'), 'C_jnn').name),
        ('c_bj_tjn', 'node', net.get('C_bj'),
         intf_to(net.get('C_bj'), 'C_tjn').name),
    ]
    for key, kind, node, iface in captures:
        if kind == 'root':
            session.add_root(key, iface)
        else:
            session.add_node(key, node, iface)
    session.start()
    return session


def _measure_with_captures(net, cfg, out_dir, label, count=5):
    n1 = cfg.network(1)
    bj = cfg.site('bj')
    sh = cfg.site('sh')
    src_addr = cfg.cloud_address(n1, bj, 1, 1)
    dst_addr = cfg.cloud_address(n1, sh, 1, 1)
    session = _capture_topology(net, cfg, os.path.join(out_dir, label))
    ping_output, ping_rtts = direct_ping(
        net, cfg.endpoint_node(bj, 1, 1), src_addr, dst_addr,
        count=count)
    session.stop()
    captures = session.load()
    request_seqs = set()
    for rec in captures.get('h_bj', []):
        icmp = rec.get('icmp') or {}
        if (rec.get('inner_src') == src_addr
                and rec.get('inner_dst') == dst_addr
                and icmp.get('type') == 128):
            request_seqs.add(int(icmp.get('seq', -1)))
    seqs = sorted(request_seqs or set(ping_rtts))
    per_seq = {}
    for seq in seqs:
        events, forward, reply, fn, rn = build_events(
            captures, cfg, net, seq)
        segments, missing = compute_segments(events, forward, reply, fn, rn)
        per_seq[seq] = {
            'events': events,
            'segments': segments,
            'missing': missing,
            'first_missing_segment': missing[0] if missing else None,
            'composed_rtt_ms': (compose_rtt(segments)
                                if not missing else None),
            'direct_rtt_ms': ping_rtts.get(seq),
        }
    return {
        'label': label,
        'ping_output': ping_output.strip(),
        'ping_rtts': ping_rtts,
        'per_seq': per_seq,
    }


def _path_model(cfg, network, src_site, dst_site):
    """Return ordered segment keys for a directed host->host path."""
    allowed = {site.abbr for site in cfg.sites}
    via = cfg.te_via(network, src_site, dst_site)
    if via is not None:
        first = cfg.fiti.path(src_site.abbr, via.abbr, allowed=allowed)
        second = cfg.fiti.path(via.abbr, dst_site.abbr, allowed=allowed)
        core_nodes = first + second[1:]
    else:
        core_nodes = cfg.fiti.path(src_site.abbr, dst_site.abbr,
                                   allowed=allowed)
    segments = [
        ('access_out', network.id, src_site.abbr),
        ('pe_encap', network.id, src_site.abbr),
    ]
    if via is not None:
        segments.append(('waypoint', network.id, via.abbr))
    for left, right in zip(core_nodes, core_nodes[1:]):
        segments.append(('core', left, right))
    segments.extend([
        ('pe_decap', network.id, dst_site.abbr),
        ('access_in', network.id, dst_site.abbr),
    ])
    return segments


def probe_coverage(cfg, network, src_site, dst_site):
    """One ping probe observes forward path and reverse path segments."""
    cover = set()
    for a, b in ((src_site, dst_site), (dst_site, src_site)):
        for seg in _path_model(cfg, network, a, b):
            cover.add(tuple(seg))
    return cover


def segment_reuse_stats(cfg):
    probes = []
    all_segments = set()
    for network in sorted(cfg.networks, key=lambda item: int(item.id)):
        sites = [cfg.site(abbr) for abbr in network.sites]
        for src in sites:
            for dst in sites:
                if src.abbr == dst.abbr:
                    continue
                cover = probe_coverage(cfg, network, src, dst)
                probes.append((network.id, src.abbr, dst.abbr, cover))
                all_segments.update(cover)
    uncovered = set(all_segments)
    selected = []
    while uncovered:
        best = max(probes, key=lambda item: len(item[3] & uncovered))
        gain = best[3] & uncovered
        if not gain:
            break
        selected.append(best)
        uncovered -= gain
    core_slices = {}
    for slice_id, _src, _dst, cover in probes:
        for seg in cover:
            if seg[0] == 'core':
                core_slices.setdefault(seg, set()).add(slice_id)
    shared_core = {seg: sorted(ids) for seg, ids in core_slices.items()
                   if len(ids) > 1}
    return {
        'probes_full': len(probes),
        'probes_selected': len(selected),
        'saved': len(probes) - len(selected),
        'save_percent': (100.0 * (len(probes) - len(selected))
                         / len(probes)) if probes else 0.0,
        'segments_total': len(all_segments),
        'core_segments': len(core_slices),
        'shared_core_segments': len(shared_core),
        'selected_probes': [
            {'slice': sid, 'src': src, 'dst': dst}
            for sid, src, dst, _cover in selected
        ],
    }


def path_signature(cfg, network, src_site, dst_site):
    return json.dumps(_path_model(cfg, network, src_site, dst_site),
                      ensure_ascii=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description='验证分段原子化遥测')
    parser.add_argument('--config', default='configs/parallel-min.json')
    parser.add_argument('--out', default='runs/segmented-validation')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit('该验证需要 root 权限运行 Mininet，请使用 sudo')
    cfg = load_config(args.config)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    report = {}

    net = build_parallel_net(cfg)
    try:
        pending = wait_for_ready(net, cfg)
        if pending:
            raise SystemExit('端点地址仍未就绪: %s' % ','.join(pending))
        n1 = cfg.network(1)
        bj = cfg.site('bj')
        sh = cfg.site('sh')
        n17 = cfg.network(17)
        n5 = cfg.network(5)
        src1 = cfg.cloud_address(n1, bj, 1, 1)
        dst1 = cfg.cloud_address(n1, sh, 1, 1)
        n17_src = cfg.cloud_address(n17, bj, 1, 1)
        n17_dst = cfg.cloud_address(n17, sh, 1, 1)
        n5_src = cfg.cloud_address(n5, bj, 1, 1)
        n5_dst = cfg.cloud_address(n5, cfg.site('xa'), 1, 1)
        c_bj = net.get('C_bj')
        iface = intf_to(c_bj, 'C_tjn').name

        # 1. 基线
        baseline = _measure_with_captures(net, cfg, out_dir, 'baseline')
        bj_node = cfg.endpoint_node(bj, 1, 1)
        _, base17 = direct_ping(net, bj_node, n17_src, n17_dst, count=5)
        _, base5 = direct_ping(net, bj_node, n5_src, n5_dst, count=5)

        # 2. 在 C_bj -> C_tjn 注入 50ms 延迟
        _netem_delay(c_bj, iface, '50ms')
        delayed = _measure_with_captures(net, cfg, out_dir, 'delay50')
        _, delay17 = direct_ping(net, bj_node, n17_src, n17_dst, count=5)
        _, delay5 = direct_ping(net, bj_node, n5_src, n5_dst, count=5)
        _netem_clear(c_bj, iface)

        # 3. 100% 丢包
        _netem_loss(c_bj, iface, '100%')
        loss = _measure_with_captures(net, cfg, out_dir, 'loss100',
                                      count=3)
        _netem_clear(c_bj, iface)

        # 4. 缓存快照（保存延迟场景的组合结果，供 TE 变更后检查失效）
        cache = {
            'path_signature': path_signature(cfg, n1, bj, sh),
            'composed_rtt_ms': None,
            'direct_rtt_ms': None,
        }
        seqs = sorted(delayed['per_seq'])
        composed = [delayed['per_seq'][s]['composed_rtt_ms']
                    for s in seqs
                    if delayed['per_seq'][s]['composed_rtt_ms'] is not None]
        if composed:
            cache['composed_rtt_ms'] = sum(composed) / len(composed)
        if delayed['ping_rtts']:
            cache['direct_rtt_ms'] = sum(delayed['ping_rtts'].values()) / len(
                delayed['ping_rtts'])
    finally:
        net.stop()

    # 5. 修改 TE 路径（slice1 via zhz -> via nch），重建拓扑
    raw = json.loads(open(cfg.path, encoding='utf-8').read())
    raw['fiti_topology'] = os.path.abspath(
        os.path.join(os.path.dirname(cfg.path), 'fiti.json'))
    for path in raw.get('te_paths', []):
        if int(path.get('network', -1)) == 1:
            path['via'] = 'nch'
    changed_path = os.path.join(out_dir, 'parallel-min-te-nch.json')
    with open(changed_path, 'w', encoding='utf-8') as handle:
        json.dump(raw, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    cfg2 = load_config(changed_path)
    net2 = build_parallel_net(cfg2)
    try:
        pending = wait_for_ready(net2, cfg2)
        if pending:
            raise SystemExit('新拓扑端点地址未就绪: %s' % ','.join(pending))
        n1b = cfg2.network(1)
        src1b = cfg2.cloud_address(n1b, cfg2.site('bj'), 1, 1)
        dst1b = cfg2.cloud_address(n1b, cfg2.site('sh'), 1, 1)
        _, new_direct = direct_ping(
            net2, cfg2.endpoint_node(cfg2.site('bj'), 1, 1),
            src1b, dst1b, count=5)
        new_signature = path_signature(cfg2, n1b, cfg2.site('bj'),
                                       cfg2.site('sh'))
        te_change = {
            'old_signature': cache['path_signature'],
            'new_signature': new_signature,
            'signature_changed': cache['path_signature'] != new_signature,
            'cache_invalidated': cache['path_signature'] != new_signature,
            'old_cached_rtt_ms': cache['direct_rtt_ms'],
            'new_direct_rtt_ms': (sum(new_direct.values()) / len(new_direct)
                                  if new_direct else None),
            'new_direct_rtts': new_direct,
        }
    finally:
        net2.stop()

    def summarize_measure(measure):
        chunks = []
        for item in measure['per_seq'].values():
            if item['composed_rtt_ms'] is not None:
                chunks.append(item)
        if not chunks:
            return {'label': measure['label'], 'composed_ok': False,
                    'ping_rtts': measure['ping_rtts'],
                    'missing': measure['per_seq']}
        seg_sum = {}
        for item in chunks:
            for name, value in item['segments'].items():
                seg_sum.setdefault(name, []).append(value)
        composed_avg = sum(item['composed_rtt_ms'] for item in chunks) / len(
            chunks)
        direct_avg = sum(item['direct_rtt_ms'] for item in chunks) / len(
            chunks)
        return {
            'label': measure['label'],
            'composed_ok': True,
            'samples': len(chunks),
            'composed_rtt_ms': composed_avg,
            'direct_rtt_ms': direct_avg,
            'error_ms': composed_avg - direct_avg,
            'segments_ms': {
                name: sum(values) / len(values)
                for name, values in seg_sum.items()
            },
            'per_seq': measure['per_seq'],
        }

    base_sum = summarize_measure(baseline)
    delay_sum = summarize_measure(delayed)
    localized = {}
    for seq, item in loss['per_seq'].items():
        localized[str(seq)] = item.get('first_missing_segment')
    loss_summary = {
        'ping_100_loss': all(v == 0 for v in loss['ping_rtts'].values())
        or len(loss['ping_rtts']) == 0,
        'localized_segment_by_seq': localized,
        'ping_output': loss['ping_output'],
        'per_seq': loss['per_seq'],
    }
    attribution = {}
    if base_sum.get('composed_ok') and delay_sum.get('composed_ok'):
        for name in delay_sum['segments_ms']:
            base_value = base_sum['segments_ms'].get(name)
            delay_value = delay_sum['segments_ms'].get(name)
            if base_value is not None and delay_value is not None:
                attribution[name] = delay_value - base_value
    report = {
        'baseline': base_sum,
        'delay50': delay_sum,
        'delay_delta_ms_by_segment': attribution,
        'shared_slice_direct': {
            'slice17_bj_sh_baseline_ms': sum(base17.values()) / len(base17),
            'slice17_bj_sh_delay50_ms': sum(delay17.values()) / len(delay17),
            'slice17_delta_ms': (sum(delay17.values()) / len(delay17)
                                 - sum(base17.values()) / len(base17)),
            'slice5_bj_xa_baseline_ms': sum(base5.values()) / len(base5),
            'slice5_bj_xa_delay50_ms': sum(delay5.values()) / len(delay5),
            'slice5_delta_ms': (sum(delay5.values()) / len(delay5)
                                - sum(base5.values()) / len(base5)),
        },
        'loss100': loss_summary,
        'te_change': te_change,
        'probe_reuse_min20': segment_reuse_stats(cfg),
    }
    report_path = os.path.join(out_dir, 'report.json')
    with open(report_path, 'w', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print(json.dumps({
        'baseline': {k: base_sum.get(k) for k in
                     ('composed_rtt_ms', 'direct_rtt_ms', 'error_ms')},
        'delay50': {k: delay_sum.get(k) for k in
                    ('composed_rtt_ms', 'direct_rtt_ms', 'error_ms')},
        'delay_delta_top': sorted(attribution.items(),
                                  key=lambda item: abs(item[1]),
                                  reverse=True)[:5],
        'loss100': {k: loss_summary.get(k) for k in
                    ('ping_100_loss', 'localized_segment_by_seq')},
        'te_change': te_change,
        'probe_reuse_min20': {
            k: report['probe_reuse_min20'][k] for k in
            ('probes_full', 'probes_selected', 'save_percent',
             'segments_total', 'shared_core_segments')},
        'report': report_path,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
