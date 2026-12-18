#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Endpoint-side Pingmesh probe agent.

Runs inside a cloud-host network namespace (``cl_<site>_<host>``).  The
controller talks to it over a Unix socket; it invokes ``ping6`` bound to the
slice endpoint source address and returns the parsed result.  Only stdlib is
used so the agent is lightweight in every host netns.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socketserver
import subprocess
import sys

LOSS_RE = re.compile(r'(\d+) packets transmitted, (\d+) received')
PCT_RE = re.compile(r'([\d.]+)% packet loss')
RTT_RE = re.compile(r'min/avg/max/(?:mdev|stddev) = '
                    r'([\d.]+)/([\d.]+)/([\d.]+)')
UNREACHABLE_MARKERS = ('Network is unreachable', 'unreachable',
                       'Cannot assign requested address',
                       'Temporary failure in name resolution')


def build_ping_command(src, dst, count=3, interval=0.2, timeout=1.0):
    return [
        'ping6', '-c', str(int(count)),
        '-i', str(interval), '-W', str(timeout),
        '-I', str(src), str(dst),
    ]


def parse_ping_result(output, count=3):
    """Parse ping6 output into a JSON-friendly probe result."""
    match = LOSS_RE.search(output)
    pct = PCT_RE.search(output)
    if match and pct:
        sent = int(match.group(1))
        received = int(match.group(2))
        rtt = RTT_RE.search(output)
        return {
            'ok': True,
            'sent': sent,
            'received': received,
            'loss_percent': float(pct.group(1)),
            'rtt_min_ms': float(rtt.group(1)) if rtt else None,
            'rtt_avg_ms': float(rtt.group(2)) if rtt else None,
            'rtt_max_ms': float(rtt.group(3)) if rtt else None,
            'error': None,
        }
    error = (output or '').strip()
    low = error.lower()
    if any(marker.lower() in low for marker in UNREACHABLE_MARKERS):
        # Kernel-side immediate failure: still a valid 100% loss sample but
        # keep the error text so the controller can retry during IPv6 DAD.
        return {
            'ok': False,
            'sent': int(count),
            'received': 0,
            'loss_percent': 100.0,
            'rtt_min_ms': None,
            'rtt_avg_ms': None,
            'rtt_max_ms': None,
            'error': error[-400:] or 'unreachable',
        }
    return {
        'ok': False,
        'sent': int(count),
        'received': 0,
        'loss_percent': 100.0,
        'rtt_min_ms': None,
        'rtt_avg_ms': None,
        'rtt_max_ms': None,
        'error': error[-400:] or 'ping6 没有返回统计信息',
    }


def run_probe(request):
    src = str(request['src'])
    dst = str(request['dst'])
    count = int(request.get('count', 3))
    interval = float(request.get('interval', 0.2))
    timeout = float(request.get('timeout', 1.0))
    command = build_ping_command(src, dst, count, interval, timeout)
    wait = max(5.0, count * (max(interval, 0.2) + timeout) + 3.0)
    try:
        proc = subprocess.run(command, capture_output=True, text=True,
                              timeout=wait)
        output = (proc.stdout or '') + '\n' + (proc.stderr or '')
        return parse_ping_result(output, count=count)
    except subprocess.TimeoutExpired:
        return parse_ping_result('probe timeout', count=count)
    except Exception as exc:  # noqa: BLE001 - report every agent failure
        return parse_ping_result('agent error: %s' % exc, count=count)


class _AgentServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, path, node):
        self.node = node
        super().__init__(path, _AgentHandler)


class _AgentHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        try:
            request = json.loads(line.decode('utf-8'))
            cmd = str(request.get('cmd', 'probe'))
            if cmd == 'status':
                result = {'ok': True, 'node': self.server.node,
                          'pid': os.getpid()}
            elif cmd == 'probe':
                result = run_probe(request)
            else:
                result = {'ok': False, 'error': '未知命令: %s' % cmd}
        except Exception as exc:  # noqa: BLE001
            result = {'ok': False, 'error': str(exc)}
        self.wfile.write((json.dumps(result, ensure_ascii=False) + '\n')
                         .encode('utf-8'))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Pingmesh 端点探针 agent')
    parser.add_argument('--socket', required=True)
    parser.add_argument('--pidfile', default=None)
    parser.add_argument('--node', default='')
    args = parser.parse_args(argv)
    socket_path = os.path.abspath(args.socket)
    os.makedirs(os.path.dirname(socket_path), exist_ok=True)
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    server = _AgentServer(socket_path, args.node)
    os.chmod(socket_path, 0o666)
    if args.pidfile:
        with open(args.pidfile, 'w', encoding='utf-8') as handle:
            handle.write(str(os.getpid()))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if os.path.exists(socket_path):
            try:
                os.unlink(socket_path)
            except OSError:
                pass


if __name__ == '__main__':
    sys.exit(main())
