#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unix-socket client for the parallel-network slice-lifecycle agent."""

from __future__ import annotations

import argparse
import json
import socket
import sys

DEFAULT_SOCKET = '/tmp/parallel_slice.sock'


def request(path, payload):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(path)
    sock.sendall((json.dumps(payload, ensure_ascii=False) + '\n')
                 .encode('utf-8'))
    data = b''
    while not data.endswith(b'\n'):
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    sock.close()
    return json.loads(data.decode('utf-8'))


def main(argv=None):
    parser = argparse.ArgumentParser(description='并行网络切片热配置客户端')
    parser.add_argument('--socket', default=DEFAULT_SOCKET)
    sub = parser.add_subparsers(dest='cmd', required=True)

    add = sub.add_parser('add', help='热加一个切片')
    add.add_argument('--id', type=int, required=True)
    add.add_argument('--vpn', choices=('l3', 'l2'), default='l3')
    add.add_argument('--sites', required=True,
                     help='逗号分隔的站点简称，如 bj,sh')

    delete = sub.add_parser('del', help='热删一个切片')
    delete.add_argument('--id', type=int, required=True)

    sub.add_parser('list')
    sub.add_parser('status')

    args = parser.parse_args(argv)
    if args.cmd == 'add':
        sites = [item.strip() for item in args.sites.split(',') if item.strip()]
        payload = {'cmd': 'add', 'id': args.id, 'vpn': args.vpn,
                   'sites': sites}
    elif args.cmd == 'del':
        payload = {'cmd': 'del', 'id': args.id}
    else:
        payload = {'cmd': args.cmd}

    try:
        response = request(args.socket, payload)
    except Exception as exc:
        raise SystemExit('slice agent 控制接口错误: %s' % exc)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
