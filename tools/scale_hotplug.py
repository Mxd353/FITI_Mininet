#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在运行中的 41 站点拓扑上逐步热加稀疏切片并监控系统资源。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.config import load_config
from parallel.control import _port_maps, _site_macs
from parallel.hotplug import add_slice
from parallel.p4 import runtime_names
from parallel.runtime import build_parallel_net
from parallel.topology import cloud_name
from verify.runner import wait_for_ready

SIZES = [2, 3, 4, 5, 4, 3, 2, 5, 4, 3]
HUBS = ['bj', 'sh', 'xa', 'nj', 'wh', 'cd', 'gz', 'szh', 'pku', 'tju']


def generate_sites(cfg, slice_id):
    abbrs = [site.abbr for site in cfg.sites]
    hubs = [item for item in HUBS if item in abbrs] or abbrs
    vpn = 'l3' if slice_id % 4 in (1, 2) else 'l2'
    if slice_id == 25 and 'bj' in abbrs and 'sh' in abbrs:
        members = ['bj', 'sh']
    else:
        members = [hubs[(slice_id - 5) % len(hubs)]]
    size = SIZES[(slice_id - 5) % len(SIZES)]
    step = 1
    while len(members) < size:
        cand = abbrs[((slice_id - 5) * 7 + step * 5) % len(abbrs)]
        if cand not in members:
            members.append(cand)
        step += 1
    return vpn, members


def read_kv(path, key):
    try:
        with open(path, encoding='utf-8') as handle:
            for line in handle:
                if line.startswith(key + ':'):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


def read_meminfo():
    data = {}
    try:
        with open('/proc/meminfo', encoding='utf-8') as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2:
                    data[parts[0].rstrip(':')] = int(parts[1])
    except OSError:
        pass
    return data


def read_cgroup_memory():
    for path in ('/sys/fs/cgroup/memory.current',
                 '/sys/fs/cgroup/memory/memory.usage_in_bytes'):
        try:
            with open(path, encoding='utf-8') as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            pass
    return None


def read_cgroup_cpu_usec():
    for path in ('/sys/fs/cgroup/cpu.stat',
                 '/sys/fs/cgroup/cpuacct/cpuacct.usage'):
        try:
            with open(path, encoding='utf-8') as handle:
                if path.endswith('cpu.stat'):
                    for line in handle:
                        if line.startswith('usage_usec'):
                            return int(line.split()[1])
                else:
                    return int(handle.read().strip()) // 1000
        except (OSError, ValueError):
            pass
    return None


def read_proc_stats():
    procs = 0
    rss_kb = 0
    bmv2 = 0
    netns = set()
    try:
        entries = os.listdir('/proc')
    except OSError:
        return {'procs': 0, 'rss_kb': 0, 'simple_switch': 0,
                'netns': 0}
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        base = '/proc/%d' % pid
        try:
            with open(base + '/status', encoding='utf-8') as handle:
                name = ''
                rss = 0
                for line in handle:
                    if line.startswith('Name:'):
                        name = line.split(None, 1)[1].strip()
                    elif line.startswith('VmRSS:'):
                        rss = int(line.split()[1])
                procs += 1
                rss_kb += rss
                if name == 'simple_switch':
                    bmv2 += 1
        except (OSError, ValueError, IndexError):
            continue
        try:
            link = os.readlink(base + '/ns/net')
            netns.add(link)
        except OSError:
            pass
    return {'procs': procs, 'rss_kb': rss_kb,
            'simple_switch': bmv2, 'netns': len(netns)}


def root_iface_count():
    try:
        with open('/proc/net/dev', encoding='utf-8') as handle:
            names = []
            for line in handle:
                if ':' in line:
                    names.append(line.split(':', 1)[0].strip())
            return sum(1 for name in names if name and name != 'lo')
    except OSError:
        return 0


class ResourceSampler(threading.Thread):
    def __init__(self, interval=1.0):
        super().__init__(daemon=True)
        self.interval = interval
        self.stop_event = threading.Event()
        self.samples = []
        self.lock = threading.Lock()
        self.start_time = time.time()
        self.last_cpu = read_cgroup_cpu_usec()
        self.last_wall = time.time()

    def sample(self, tag=''):
        now = time.time()
        mem = read_meminfo()
        cg_mem = read_cgroup_memory()
        cpu = read_cgroup_cpu_usec()
        cpu_pct = None
        if (cpu is not None and self.last_cpu is not None
                and now > self.last_wall):
            cpu_pct = (cpu - self.last_cpu) / ((now - self.last_wall) * 1e6) * 100.0
        self.last_cpu = cpu
        self.last_wall = now
        stats = read_proc_stats()
        try:
            load1 = os.getloadavg()[0]
        except OSError:
            load1 = None
        item = {
            't': round(now - self.start_time, 3),
            'tag': tag,
            'mem_available_kb': mem.get('MemAvailable'),
            'mem_free_kb': mem.get('MemFree'),
            'mem_total_kb': mem.get('MemTotal'),
            'cgroup_memory_bytes': cg_mem,
            'cgroup_cpu_pct': (round(cpu_pct, 1)
                               if cpu_pct is not None else None),
            'load1': load1,
            'root_ifaces': root_iface_count(),
            **stats,
        }
        with self.lock:
            self.samples.append(item)
        return item

    def run(self):
        while not self.stop_event.is_set():
            self.sample()
            self.stop_event.wait(self.interval)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=3)

    def latest(self):
        with self.lock:
            return self.samples[-1] if self.samples else None

    def summary(self):
        with self.lock:
            items = list(self.samples)
        if not items:
            return {}

        def maxv(key):
            values = [x[key] for x in items if x.get(key) is not None]
            return max(values) if values else None

        def minv(key):
            values = [x[key] for x in items if x.get(key) is not None]
            return min(values) if values else None

        return {
            'samples': len(items),
            'peak_cgroup_memory_bytes': maxv('cgroup_memory_bytes'),
            'peak_rss_kb': maxv('rss_kb'),
            'min_mem_available_kb': minv('mem_available_kb'),
            'peak_procs': maxv('procs'),
            'peak_netns': maxv('netns'),
            'peak_root_ifaces': maxv('root_ifaces'),
            'peak_simple_switch': maxv('simple_switch'),
            'peak_cgroup_cpu_pct': maxv('cgroup_cpu_pct'),
        }


def ping_check(net, cfg, network):
    sites = list(network.sites)
    if len(sites) < 2:
        return {'ok': False, 'error': 'slice has less than 2 sites'}
    src_site = cfg.site(sites[0])
    dst_site = cfg.site(sites[1])
    src = cfg.cloud_address(network, src_site, 1, 1)
    dst = cfg.cloud_address(network, dst_site, 1, 1)
    out = net.get(cfg.endpoint_node(src_site, 1, 1)).cmd(
        'ping6 -c 1 -W 2 -I %s %s' % (src, dst))
    ok = '1 received' in out or '1 packets transmitted, 1 received' in out
    return {'ok': bool(ok), 'src': src, 'dst': dst,
            'output': out.strip()[-240:]}


def main(argv=None):
    parser = argparse.ArgumentParser(description='41 站点稀疏切片热加载规模测试')
    parser.add_argument('--config', default='configs/parallel.json')
    parser.add_argument('--max-id', type=int, default=400)
    parser.add_argument('--checkpoints', default='10,20,40,60,80,100,120,150,200,250,300,350,400')
    parser.add_argument('--monitor-interval', type=float, default=1.0)
    parser.add_argument('--out', default='runs/scale-hotplug')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit('需要 root 权限运行 Mininet')
    cfg = load_config(args.config)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    checkpoints = sorted({int(item) for item in args.checkpoints.split(',')
                          if item.strip()} | {args.max_id})
    existing = {int(item.id) for item in cfg.networks}
    sampler = ResourceSampler(args.monitor_interval)
    sampler.start()
    report = {
        'config': os.path.abspath(cfg.path),
        'sites': len(cfg.sites),
        'base_slices': len(cfg.networks),
        'max_id': args.max_id,
        'checkpoints': [],
        'add_errors': [],
        'started_at': time.time(),
        'samples_file': os.path.join(out_dir, 'resources.jsonl'),
    }
    net = None
    phase_start = time.time()
    try:
        net = build_parallel_net(cfg)
        report['topology_build_seconds'] = round(time.time() - phase_start, 2)
        pending = wait_for_ready(net, cfg)
        report['initial_pending'] = pending
        names = runtime_names(cfg.p4_json)
        switch_ports = _port_maps(net, cfg)
        macs = _site_macs(net, cfg)
        for slice_id in range(1, args.max_id + 1):
            if slice_id in existing:
                continue
            vpn, sites = generate_sites(cfg, slice_id)
            t0 = time.time()
            error = None
            try:
                add_slice(net, cfg, slice_id, vpn, sites, names=names,
                          switch_ports=switch_ports, macs=macs)
            except Exception as exc:  # noqa: BLE001
                error = '%s: %s' % (type(exc).__name__, exc)
                report['add_errors'].append({
                    'slice_id': slice_id, 'error': error,
                    'elapsed': round(time.time() - phase_start, 2),
                })
                print('*** ADD FAILED slice %d: %s' % (slice_id, error),
                      flush=True)
                break
            add_seconds = time.time() - t0
            if slice_id in checkpoints:
                time.sleep(1.8)  # 等新端点完成 DAD
                check_net = cfg.network(slice_id)
                ping_result = ping_check(net, cfg, check_net)
                sample = sampler.sample('checkpoint-%d' % slice_id)
                item = {
                    'slice_count': len(cfg.networks),
                    'last_slice_id': slice_id,
                    'last_vpn': vpn,
                    'last_sites': sites,
                    'memberships': sum(len(n.sites) for n in cfg.networks),
                    'elapsed_seconds': round(time.time() - phase_start, 2),
                    'add_seconds': round(add_seconds, 3),
                    'ping': ping_result,
                    'sample': sample,
                    'disk_free_bytes': shutil.disk_usage('/').free,
                }
                report['checkpoints'].append(item)
                print('CHECKPOINT slices=%d id=%d elapsed=%.1fs '
                      'cgroup_mem=%.2fGB rss=%.2fGB min_avail=%.2fGB '
                      'procs=%d netns=%d bmv2=%d ping=%s'
                      % (len(cfg.networks), slice_id,
                         item['elapsed_seconds'],
                         (sample.get('cgroup_memory_bytes') or 0) / 1e9,
                         (sample.get('rss_kb') or 0) / 1e6,
                         (sample.get('mem_available_kb') or 0) / 1e6,
                         sample.get('procs') or 0,
                         sample.get('netns') or 0,
                         sample.get('simple_switch') or 0,
                         ping_result['ok']), flush=True)
    except Exception as exc:  # noqa: BLE001
        report['fatal_error'] = '%s: %s' % (type(exc).__name__, exc)
        print('*** FATAL: %s' % report['fatal_error'], flush=True)
    finally:
        sampler.sample('before-cleanup')
        cleanup_start = time.time()
        if net is not None:
            try:
                net.stop()
                report['cleanup_seconds'] = round(time.time() - cleanup_start, 2)
            except Exception as exc:  # noqa: BLE001
                report['cleanup_error'] = str(exc)
        sampler.sample('after-cleanup')
        sampler.stop()
        report['finished_at'] = time.time()
        report['elapsed_total_seconds'] = round(
            report['finished_at'] - report['started_at'], 2)
        report['resource_summary'] = sampler.summary()
        report['final_slice_count'] = len(cfg.networks) if net is not None else None
        with open(report['samples_file'], 'w', encoding='utf-8') as handle:
            for item in sampler.samples:
                handle.write(json.dumps(item, ensure_ascii=False) + '\n')
        report_path = os.path.join(out_dir, 'report.json')
        with open(report_path, 'w', encoding='utf-8') as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        print('REPORT %s' % report_path, flush=True)
        print('SUMMARY %s' % json.dumps({
            'final_slice_count': report.get('final_slice_count'),
            'elapsed_total_seconds': report['elapsed_total_seconds'],
            'cleanup_seconds': report.get('cleanup_seconds'),
            'resource_summary': report['resource_summary'],
            'errors': report.get('add_errors'),
            'fatal_error': report.get('fatal_error'),
        }, ensure_ascii=False), flush=True)
    return 0 if not report.get('fatal_error') else 1


if __name__ == '__main__':
    sys.exit(main())
