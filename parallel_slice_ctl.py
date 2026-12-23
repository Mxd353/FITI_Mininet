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
    add.add_argument('--persistent', '--permanent', dest='persistent',
                     action='store_true',
                     help='永久配置：写回 config JSON，重启后仍保留')

    delete = sub.add_parser(
        'del', help='热删一个切片（永久配置会同时从 config JSON 移除）')
    delete.add_argument('--id', type=int, required=True)

    te_add = sub.add_parser('te-add', help='运行时新增 TE 路径')
    te_add.add_argument('--network', type=int, required=True)
    te_add.add_argument('--src', required=True)
    te_add.add_argument('--dst', required=True)
    te_add.add_argument('--via', required=True)
    te_del = sub.add_parser('te-del', help='运行时删除 TE 路径')
    te_del.add_argument('--network', type=int, required=True)
    te_del.add_argument('--src', required=True)
    te_del.add_argument('--dst', required=True)
    te_del.add_argument('--via', default=None)
    sub.add_parser('te-list', help='列出当前 TE 路径')

    sub.add_parser('list')
    sub.add_parser('status')

    args = parser.parse_args(argv)
    if args.cmd == 'add':
        sites = [item.strip() for item in args.sites.split(',') if item.strip()]
        payload = {'cmd': 'add', 'id': args.id, 'vpn': args.vpn,
                   'sites': sites, 'persistent': bool(args.persistent)}
    elif args.cmd == 'del':
        payload = {'cmd': 'del', 'id': args.id}
    elif args.cmd == 'te-add':
        payload = {'cmd': 'te-add', 'network': args.network,
                   'src': args.src, 'dst': args.dst, 'via': args.via}
    elif args.cmd == 'te-del':
        payload = {'cmd': 'te-del', 'network': args.network,
                   'src': args.src, 'dst': args.dst, 'via': args.via}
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
