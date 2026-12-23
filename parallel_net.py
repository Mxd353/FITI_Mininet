#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中关村主干网并行网络仿真 CLI。

用法:
  python3 parallel_net.py --dump
  sudo python3 parallel_net.py
  sudo python3 parallel_net.py --no-cli
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time

from mininet.cli import CLI
from mininet.log import setLogLevel

from fiti.log import ensure_log_dir
from fiti.paths import PROJECT_ROOT
from parallel.config import DEFAULT_CONFIG, dump_config, load_config
from parallel.topology import ParallelTopology


def _dump(cfg):
    dump_config(cfg)
    topo = ParallelTopology(cfg)
    switches = sorted(topo.switches())
    p4_switches = []
    ovs_switches = []
    for name in switches:
        cls = topo.nodeInfo(name).get('cls')
        (ovs_switches if cls is not None else p4_switches).append(name)
    print()
    print('BMv2/P4 交换机（%d）: %s'
          % (len(p4_switches), ' '.join(p4_switches)))
    print('OVS 接入交换机（%d）: %s'
          % (len(ovs_switches), ' '.join(ovs_switches)))
    print('主机: %s' % ' '.join(sorted(topo.hosts())))
    print('链路:')
    for link in topo.links():
        print('  %s - %s' % (link[0], link[1]))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='中关村主干网并行网络 Mininet/BMv2 仿真')
    parser.add_argument('--config', default=DEFAULT_CONFIG,
                        help='并行网络配置 (默认: %(default)s)')
    parser.add_argument('--dump', action='store_true',
                        help='只打印拓扑和地址规划，不启动 Mininet')
    parser.add_argument('--no-cli', action='store_true',
                        help='启动后不进入 Mininet CLI')
    parser.add_argument('--no-install', action='store_true',
                        help='只启动拓扑，不下发 P4 表项')
    parser.add_argument('--evpn-socket', default='/tmp/parallel_evpn.sock',
                        help='EVPN 动态路由 agent 的 Unix socket')
    parser.add_argument('--no-evpn-agent', action='store_true',
                        help='不启动 EVPN 动态路由 agent')
    parser.add_argument('--slice-socket', default='/tmp/parallel_slice.sock',
                        help='切片热配置 agent 的 Unix socket')
    parser.add_argument('--no-slice-agent', action='store_true',
                        help='不启动切片热配置 agent')
    parser.add_argument('--pingmesh-socket', default='/tmp/parallel_pingmesh.sock',
                        help='Pingmesh 控制服务的 Unix socket')
    parser.add_argument('--no-pingmesh-service', action='store_true',
                        help='不启动 Pingmesh 控制服务')
    parser.add_argument('--state-file',
                        default=os.path.join(PROJECT_ROOT, 'runs',
                                             'parallel_state.json'),
                        help='运行时切片/TE 状态恢复文件')
    parser.add_argument('--no-state', action='store_true',
                        help='不读取也不写入运行时状态文件')
    parser.add_argument('--p4-json', default=None,
                        help='P4 编译产物路径')
    parser.add_argument('--thrift-base', type=int, default=None,
                        help='Thrift 端口基址')
    parser.add_argument('--log-dir', default=None,
                        help='bmv2 日志目录')
    parser.add_argument('--log', default='info',
                        choices=('debug', 'info', 'warning', 'error',
                                 'critical'))
    args = parser.parse_args(argv)
    setLogLevel(args.log)

    cfg = load_config(args.config)
    if args.dump:
        _dump(cfg)
        return 0

    if os.geteuid() != 0:
        raise SystemExit('Mininet/BMv2 需要 root 权限，请使用 sudo 运行')

    from parallel.runtime import build_parallel_net

    log_dir = ensure_log_dir(args.log_dir)
    state_path = None if args.no_state else os.path.abspath(args.state_file)

    def _handle_signal(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if not args.no_install and state_path:
        from parallel.state import restore_te_paths
        restored_te = restore_te_paths(cfg, state_path)
        if restored_te:
            print('*** 状态恢复: %d 条运行时 TE 路径' % restored_te)
    net = None
    evpn_agent = None
    slice_agent = None
    pingmesh_service = None
    try:
        net = build_parallel_net(
            cfg,
            json_path=args.p4_json,
            thrift_base=args.thrift_base,
            log_dir=log_dir,
            install_rules=not args.no_install)
        print('*** 并行网络已启动')
        print('*** 交换机: %s' % ' '.join(sorted(sw.name for sw in net.switches)))
        if not args.no_install and state_path:
            from parallel.state import restore_ephemeral_slices
            restored, errors = restore_ephemeral_slices(net, cfg, state_path)
            if restored:
                print('*** 状态恢复: %d 个临时切片 %s'
                      % (len(restored), restored))
            for item in errors:
                print('*** 状态恢复失败: %s' % item)
        if not args.no_install and not args.no_evpn_agent:
            from parallel.evpn_agent import start_evpn_agent
            evpn_agent = start_evpn_agent(net, cfg, args.evpn_socket)
            print('*** EVPN agent: %s' % evpn_agent.socket_path)
        if not args.no_install and not args.no_slice_agent:
            from parallel.slice_agent import start_slice_agent
            slice_agent = start_slice_agent(
                net, cfg, args.slice_socket, state_path=state_path)
            print('*** slice agent: %s' % slice_agent.socket_path)
        if not args.no_install and not args.no_pingmesh_service:
            from parallel.pingmesh import start_pingmesh_service
            pingmesh_service = start_pingmesh_service(
                net, cfg, args.pingmesh_socket)
            print('*** Pingmesh service: %s' % pingmesh_service.socket_path)
        if args.no_cli:
            while True:
                time.sleep(1)
        CLI(net)
    except KeyboardInterrupt:
        print('\n*** 收到中断，正在清理')
        return 130
    finally:
        if pingmesh_service is not None:
            from parallel.pingmesh import stop_pingmesh_service
            stop_pingmesh_service(pingmesh_service)
        if slice_agent is not None:
            from parallel.slice_agent import stop_slice_agent
            stop_slice_agent(slice_agent)
        if evpn_agent is not None:
            from parallel.evpn_agent import stop_evpn_agent
            stop_evpn_agent(evpn_agent)
        if net is not None:
            net.stop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
