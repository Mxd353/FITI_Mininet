#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unix-socket client for the parallel-network Pingmesh service."""

from __future__ import annotations

import argparse
import json
import socket
import sys

DEFAULT_SOCKET = '/tmp/parallel_pingmesh.sock'


def request(path, payload, timeout=120.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(path)
    try:
        sock.sendall((json.dumps(payload, ensure_ascii=False) + '\n')
                     .encode('utf-8'))
        data = b''
        while not data.endswith(b'\n'):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    return json.loads(data.decode('utf-8'))


def _add_probe_args(parser):
    parser.add_argument('--slices', default=None,
                        help='逗号分隔的切片 ID，例如 1,2,3；默认全部')
    parser.add_argument('--scope', choices=('site', 'endpoint'),
                        default='site', help='site=每站点代表端点，endpoint=全部端点')
    parser.add_argument('--count', type=int, default=3,
                        help='每次探测发送的 ICMPv6 包数')
    parser.add_argument('--interval', type=float, default=0.2,
                        help='ping 包间隔（秒）')
    parser.add_argument('--timeout', type=float, default=1.0,
                        help='ping 单包等待超时（秒）')
    parser.add_argument('--workers', type=int, default=16,
                        help='并发探测数')
    parser.add_argument('--one-way', dest='bidirectional',
                        action='store_false',
                        help='每个站点对只测一个方向')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Pingmesh 控制客户端')
    parser.add_argument('--socket', default=DEFAULT_SOCKET)
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status', help='查看 Pingmesh 服务状态')
    ep = sub.add_parser('endpoints', help='列出当前切片端点和探测对')
    _add_probe_args(ep)

    run = sub.add_parser('run', help='立即执行一轮 Pingmesh 探测')
    _add_probe_args(run)
    run.add_argument('--include-records', action='store_true',
                     help='返回本次全部明细记录')

    start = sub.add_parser('start', help='启动周期 Pingmesh 探测')
    _add_probe_args(start)
    start.add_argument('--interval-seconds', type=float, default=5.0,
                       help='两轮探测之间的间隔（秒）')
    start.add_argument('--rounds', type=int, default=0,
                       help='总轮数，0 表示一直运行')

    sub.add_parser('stop', help='停止周期探测')

    res = sub.add_parser('results', help='查看已采集结果和汇总')
    res.add_argument('--limit', type=int, default=100,
                     help='只返回最近 N 条记录，0 表示全部')

    args = parser.parse_args(argv)
    payload = {'cmd': args.cmd}
    if args.cmd in ('endpoints', 'run', 'start'):
        payload.update({
            'slices': args.slices,
            'scope': args.scope,
            'count': args.count,
            'interval': args.interval,
            'timeout': args.timeout,
            'workers': args.workers,
            'bidirectional': bool(args.bidirectional),
        })
    if args.cmd == 'run':
        payload['include_records'] = bool(args.include_records)
    if args.cmd == 'start':
        payload['interval_seconds'] = args.interval_seconds
        payload['rounds'] = args.rounds
    if args.cmd == 'results':
        payload['limit'] = args.limit

    try:
        response = request(args.socket, payload)
    except Exception as exc:
        raise SystemExit('Pingmesh 控制接口错误: %s' % exc)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
