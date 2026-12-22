#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按预配置静态拓扑启动大规模切片并监控资源（用于 4000 切片实验）。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.config import load_config
from parallel.hotplug import slice_usage
from parallel.runtime import build_parallel_net
from tools.scale_hotplug import ResourceSampler, ping_check
from verify.runner import wait_for_ready


def main(argv=None):
    parser = argparse.ArgumentParser(description='静态大规模切片启动测试')
    parser.add_argument('--config', required=True)
    parser.add_argument('--ping-ids', default='1,2,3,4,25,100,500,1000,2000,3000,4000')
    parser.add_argument('--monitor-interval', type=float, default=1.0)
    parser.add_argument('--out', default='runs/scale-static-4000')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit('需要 root 权限运行 Mininet')
    cfg = load_config(args.config)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    sampler = ResourceSampler(args.monitor_interval)
    sampler.start()
    started = time.time()
    report = {
        'config': os.path.abspath(cfg.path),
        'sites': len(cfg.sites),
        'slices': len(cfg.networks),
        'memberships': sum(len(n.sites) for n in cfg.networks),
        'l3_slices': sum(1 for n in cfg.networks if n.vpn == 'l3'),
        'l2_slices': sum(1 for n in cfg.networks if n.vpn == 'l2'),
        'usage_estimate': slice_usage(cfg),
        'samples_file': os.path.join(out_dir, 'resources.jsonl'),
    }
    net = None
    try:
        build_start = time.time()
        net = build_parallel_net(cfg)
        report['build_seconds'] = round(time.time() - build_start, 2)
        report['build_sample'] = sampler.sample('after-build')
        print('*** build done in %.1fs' % report['build_seconds'], flush=True)
        ready_start = time.time()
        pending = wait_for_ready(net, cfg, timeout=180)
        report['ready_seconds'] = round(time.time() - ready_start, 2)
        report['pending'] = pending
        report['ready_sample'] = sampler.sample('after-ready')
        print('*** ready in %.1fs pending=%d' % (
            report['ready_seconds'], len(pending)), flush=True)
        pings = {}
        for slice_id in [int(item) for item in args.ping_ids.split(',')
                         if item.strip()]:
            try:
                network = cfg.network(slice_id)
                pings[str(slice_id)] = ping_check(net, cfg, network)
            except Exception as exc:  # noqa: BLE001
                pings[str(slice_id)] = {'ok': False,
                                         'error': str(exc)}
            print('*** ping slice %d: %s' % (
                slice_id, pings[str(slice_id)].get('ok')), flush=True)
        report['pings'] = pings
        report['steady_sample'] = sampler.sample('steady')
        report['disk_free_bytes'] = shutil.disk_usage('/').free
    except Exception as exc:  # noqa: BLE001
        report['fatal_error'] = '%s: %s' % (type(exc).__name__, exc)
        print('*** FATAL: %s' % report['fatal_error'], flush=True)
    finally:
        cleanup_start = time.time()
        if net is not None:
            try:
                net.stop()
                report['cleanup_seconds'] = round(time.time() - cleanup_start, 2)
            except Exception as exc:  # noqa: BLE001
                report['cleanup_error'] = str(exc)
        sampler.sample('after-cleanup')
        sampler.stop()
        report['elapsed_total_seconds'] = round(time.time() - started, 2)
        report['resource_summary'] = sampler.summary()
        with open(report['samples_file'], 'w', encoding='utf-8') as handle:
            for item in sampler.samples:
                handle.write(json.dumps(item, ensure_ascii=False) + '\n')
        report_path = os.path.join(out_dir, 'report.json')
        with open(report_path, 'w', encoding='utf-8') as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        print('REPORT %s' % report_path, flush=True)
        print('SUMMARY %s' % json.dumps({
            'slices': report.get('slices'),
            'memberships': report.get('memberships'),
            'build_seconds': report.get('build_seconds'),
            'ready_seconds': report.get('ready_seconds'),
            'pending': len(report.get('pending') or []),
            'pings': {k: v.get('ok') for k, v in report.get('pings', {}).items()},
            'elapsed_total_seconds': report.get('elapsed_total_seconds'),
            'cleanup_seconds': report.get('cleanup_seconds'),
            'resource_summary': report.get('resource_summary'),
            'fatal_error': report.get('fatal_error'),
        }, ensure_ascii=False), flush=True)
    return 0 if not report.get('fatal_error') else 1


if __name__ == '__main__':
    sys.exit(main())
