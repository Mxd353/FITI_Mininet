#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime slice-lifecycle agent for the parallel-network scenario.

在已启动的 Mininet 进程内提供 Unix socket 接口，接收 JSON 请求：

    {"cmd": "add",  "id": 21, "vpn": "l3", "sites": ["bj", "sh"],
     "persistent": false}
    {"cmd": "del",  "id": 21}
    {"cmd": "list"}
    {"cmd": "status"}
    {"cmd": "te-list"}
    {"cmd": "te-add", "network": 1, "src": "bj", "dst": "sh",
     "via": "zhz"}
    {"cmd": "te-del", "network": 1, "src": "bj", "dst": "sh"}

真正的增删逻辑在 :mod:`parallel.hotplug`；本模块只做 socket 包装与串行化。
"""

from __future__ import annotations

import argparse
import json
import os
import socketserver
import threading

from parallel.config import (DEFAULT_CONFIG, ParallelConfig,
                             config_has_network, config_network_ids,
                             load_config)
from parallel.coordination import CONTROL_LOCK
from parallel.hotplug import (HotplugError, add_slice, add_te_path,
                              del_slice, del_te_path, list_slices,
                              list_te_paths, slice_usage)
from parallel.state import save_state

DEFAULT_SLICE_SOCKET = '/tmp/parallel_slice.sock'


class SliceAgentError(RuntimeError):
    pass


class ParallelSliceAgent:
    """Apply runtime slice add/del requests to the running Mininet net."""

    def __init__(self, net, cfg: ParallelConfig, state_path=None):
        self.net = net
        self.cfg = cfg
        self.lock = CONTROL_LOCK
        self.state_path = os.path.abspath(state_path) if state_path else None

    def _save_state(self):
        if not self.state_path:
            return None
        try:
            save_state(self.state_path, self.cfg)
            return None
        except Exception as exc:  # noqa: BLE001
            return str(exc)

    def add(self, payload):
        if not isinstance(payload, dict):
            raise SliceAgentError('add 请求必须是对象')
        persistent = payload.get('persistent', False)
        if not isinstance(persistent, bool):
            raise SliceAgentError('persistent 必须是布尔值')
        with self.lock:
            network = add_slice(self.net, self.cfg, payload.get('id'),
                                payload.get('vpn', 'l3'),
                                payload.get('sites') or [],
                                persistent=persistent)
            result = {'slice': {'id': network.id, 'vpn': network.vpn,
                                'vlan': network.vlan,
                                'sites': list(network.sites),
                                'persistent': persistent}}
            warning = self._save_state()
            if warning:
                result['state_warning'] = warning
            return result

    def delete(self, payload):
        if not isinstance(payload, dict):
            raise SliceAgentError('del 请求必须是对象')
        with self.lock:
            persistent = config_has_network(self.cfg.path, payload.get('id'))
            network = del_slice(self.net, self.cfg, payload.get('id'))
            result = {'slice': {'id': network.id, 'vpn': network.vpn,
                                'persistent': persistent}}
            warning = self._save_state()
            if warning:
                result['state_warning'] = warning
            return result

    def list(self):
        with self.lock:
            return {'slices': list_slices(self.cfg)}

    def status(self):
        with self.lock:
            persistent_ids = config_network_ids(self.cfg.path)
            persistent = sum(1 for item in self.cfg.networks
                             if item.id in persistent_ids)
            return {'slices': len(self.cfg.networks),
                    'persistent_slices': persistent,
                    'ephemeral_slices': len(self.cfg.networks) - persistent,
                    'te_paths': len(self.cfg.te_paths),
                    'usage': slice_usage(self.cfg)}

    def te_add(self, payload):
        if not isinstance(payload, dict):
            raise SliceAgentError('te-add 请求必须是对象')
        with self.lock:
            path = add_te_path(self.net, self.cfg,
                               payload.get('network'), payload.get('src'),
                               payload.get('dst'), payload.get('via'))
            result = {'te_path': {'network': path.network, 'src': path.src,
                                  'dst': path.dst, 'via': path.via}}
            warning = self._save_state()
            if warning:
                result['state_warning'] = warning
            return result

    def te_delete(self, payload):
        if not isinstance(payload, dict):
            raise SliceAgentError('te-del 请求必须是对象')
        with self.lock:
            path = del_te_path(self.net, self.cfg,
                               payload.get('network'), payload.get('src'),
                               payload.get('dst'), payload.get('via'))
            result = {'te_path': {'network': path.network, 'src': path.src,
                                  'dst': path.dst, 'via': path.via}}
            warning = self._save_state()
            if warning:
                result['state_warning'] = warning
            return result

    def handle(self, request):
        if not isinstance(request, dict):
            raise SliceAgentError('请求必须是 JSON 对象')
        cmd = str(request.get('cmd', ''))
        if cmd == 'add':
            return self.add(request)
        if cmd == 'del':
            return self.delete(request)
        if cmd == 'list':
            return self.list()
        if cmd == 'status':
            return self.status()
        if cmd == 'te-list':
            with self.lock:
                return {'te_paths': list_te_paths(self.cfg)}
        if cmd == 'te-add':
            return self.te_add(request)
        if cmd == 'te-del':
            return self.te_delete(request)
        raise SliceAgentError('未知命令: %s' % cmd)


class _SliceUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, agent):
        self.agent = agent
        super().__init__(path, _SliceHandler)


class _SliceHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        try:
            request = json.loads(line.decode('utf-8'))
            result = self.server.agent.handle(request)
            response = {'ok': True, 'result': result}
        except Exception as exc:
            response = {'ok': False, 'error': str(exc)}
        self.wfile.write((json.dumps(response, ensure_ascii=False) + '\n')
                         .encode('utf-8'))


def start_slice_agent(net, cfg, socket_path=DEFAULT_SLICE_SOCKET,
                      state_path=None):
    agent = ParallelSliceAgent(net, cfg, state_path=state_path)
    path = os.path.abspath(socket_path)
    if os.path.exists(path):
        os.unlink(path)
    server = _SliceUnixServer(path, agent)
    os.chmod(path, 0o666)
    thread = threading.Thread(target=server.serve_forever,
                              name='parallel-slice-agent', daemon=True)
    thread.start()
    agent.server = server
    agent.thread = thread
    agent.socket_path = path
    return agent


def stop_slice_agent(agent):
    if agent is None:
        return
    agent._save_state()
    server = getattr(agent, 'server', None)
    if server is not None:
        server.shutdown()
        server.server_close()
    path = getattr(agent, 'socket_path', None)
    if path and os.path.exists(path):
        os.unlink(path)


def main(argv=None):
    # 独立进程无法进入 Mininet 的 netns，这里只提供提示。
    parser = argparse.ArgumentParser(
        description='并行网络切片生命周期 agent（需在 parallel_net.py 内启动）')
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    parser.add_argument('--socket', default=DEFAULT_SLICE_SOCKET)
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    raise SystemExit(
        'agent 必须在已启动的 Mininet 进程内运行；请使用 '
        'parallel_net.py --slice-socket %s（配置 %s）'
        % (args.socket, cfg.path))


if __name__ == '__main__':
    raise SystemExit(main())
