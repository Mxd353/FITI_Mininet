#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone Pingmesh experiment runner on the parallel-network topology.

Starts the Mininet scenario, waits for endpoint IPv6 DAD, runs Pingmesh
rounds from endpoint agents, and writes probes.jsonl + summary.json.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parallel.config import load_config
from parallel.pingmesh import (PingmeshController, discover_endpoints,
                               summarize_records)
from parallel.runtime import build_parallel_net
from verify.runner import wait_for_ready

DEFAULT_OUT = 'runs/pingmesh'


def _parse_slices(value):
    if value in (None, '', 'all', 'ALL'):
        return None
    return [int(item.strip()) for item in value.split(',') if item.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description='运行 Pingmesh 探测')
    parser.add_argument('--config', default='configs/parallel-min.json')
    parser.add_argument('--slices', default=None,
                        help='逗号分隔的切片 ID；默认全部')
    parser.add_argument('--scope', choices=('site', 'endpoint'),
                        default='site')
    parser.add_argument('--rounds', type=int, default=1)
    parser.add_argument('--interval-seconds', type=float, default=2.0,
                        help='两轮之间的间隔（秒）')
    parser.add_argument('--count', type=int, default=3)
    parser.add_argument('--ping-interval', type=float, default=0.2)
    parser.add_argument('--timeout', type=float, default=1.0)
    parser.add_argument('--workers', type=int, default=16)
    parser.add_argument('--one-way', dest='bidirectional',
                        action='store_false')
    parser.add_argument('--out', default=None,
                        help='输出目录（默认 runs/pingmesh/<时间戳>）')
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        raise SystemExit('Pingmesh 拓扑需要 root 权限，请使用 sudo 运行')
    cfg = load_config(args.config)
    slices = _parse_slices(args.slices)
    endpoints = discover_endpoints(cfg, slices=slices, scope=args.scope)
    if not endpoints:
        raise SystemExit('没有匹配的切片端点')
    out_dir = args.out or os.path.join(
        DEFAULT_OUT, time.strftime('%Y%m%d-%H%M%S'))
    os.makedirs(out_dir, exist_ok=True)

    net = build_parallel_net(cfg)
    controller = PingmeshController(net, cfg)
    all_records = []
    try:
        pending = wait_for_ready(net, cfg)
        if pending:
            print('*** 警告：%d 台主机端点地址仍为 tentative: %s'
                  % (len(pending), ' '.join(sorted(pending)[:6])))
        for round_id in range(1, args.rounds + 1):
            started = time.time()
            records = controller.run_round(
                round_id=round_id, slices=slices, scope=args.scope,
                count=args.count, interval=args.ping_interval,
                timeout=args.timeout, workers=args.workers,
                bidirectional=args.bidirectional)
            all_records.extend(records)
            summary = summarize_records(records)
            print('*** Pingmesh round %d: probes=%d successful=%d '
                  'loss_avg=%.2f%% rtt_avg=%s ms (%.2fs)'
                  % (round_id, summary['probes'],
                     summary['successful'],
                     summary['loss_percent_avg'] or 0.0,
                     ('%.2f' % summary['rtt_avg_ms']
                      if summary['rtt_avg_ms'] is not None else 'N/A'),
                     time.time() - started))
            if round_id < args.rounds:
                time.sleep(max(0.0, args.interval_seconds
                               - (time.time() - started)))
    finally:
        controller.stop_agents()
        net.stop()

    jsonl_path = os.path.join(out_dir, 'probes.jsonl')
    with open(jsonl_path, 'w', encoding='utf-8') as handle:
        for record in all_records:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    summary_path = os.path.join(out_dir, 'summary.json')
    summary = summarize_records(all_records)
    summary.update({
        'config': os.path.abspath(cfg.path),
        'slices': slices,
        'scope': args.scope,
        'rounds': args.rounds,
        'count': args.count,
        'ping_interval': args.ping_interval,
        'timeout': args.timeout,
        'workers': args.workers,
        'bidirectional': bool(args.bidirectional),
    })
    with open(summary_path, 'w', encoding='utf-8') as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print('*** 结果: %s' % out_dir)
    print(json.dumps({key: summary[key] for key in
                      ('probes', 'successful', 'failed',
                       'loss_percent_avg', 'rtt_avg_ms')},
                     ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
