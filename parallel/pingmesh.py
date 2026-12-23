#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pingmesh controller and host-level agents for the parallel network.

Probe origin is the slice endpoint inside a cloud-host netns
(``cl_<site>_<host>``): the host agent runs ``ping6 -I <slice-address>`` so
packets enter the tenant VRF/VSI, traverse S1/E and the SRv6/L2 tunnel, and
reach another endpoint in the same slice.
"""

from __future__ import annotations

import json
import os
import socket
import socketserver
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations

from parallel.config import ParallelConfig
from parallel.coordination import CONTROL_LOCK
from parallel.pingmesh_agent import parse_ping_result
from parallel.topology import cloud_name

DEFAULT_PINGMESH_SOCKET = '/tmp/parallel_pingmesh.sock'
DEFAULT_AGENT_DIR = '/tmp/fiti_pingmesh'


# ---------------------------------------------------------------------------
# 端点发现与探测对生成（纯函数，便于单测）
# ---------------------------------------------------------------------------

def _slice_filter(cfg: ParallelConfig, slices=None):
    if slices in (None, '', 'all', 'ALL'):
        return None
    if isinstance(slices, str):
        values = [item.strip() for item in slices.split(',') if item.strip()]
        return {int(item) for item in values}
    return {int(item) for item in slices}


def discover_endpoints(cfg: ParallelConfig, slices=None, scope='site'):
    """Return probe endpoints for active slices.

    ``scope='site'`` picks one representative endpoint per member site
    (host 1, endpoint 1); ``scope='endpoint'`` includes all configured
    endpoints for every member site.
    """
    if scope not in ('site', 'endpoint'):
        raise ValueError('scope 必须是 site 或 endpoint: %s' % scope)
    selected = _slice_filter(cfg, slices)
    endpoints = []
    for network in sorted(cfg.networks, key=lambda item: int(item.id)):
        if selected is not None and int(network.id) not in selected:
            continue
        for site in sorted(cfg.network_sites(network),
                           key=lambda item: int(item.id)):
            if scope == 'site':
                choices = [(1, 1)]
            else:
                choices = [(host_id, endpoint)
                           for host_id in cfg.host_ids()
                           for endpoint in cfg.endpoint_ids()]
            for host_id, endpoint in choices:
                endpoints.append({
                    'slice_id': int(network.id),
                    'vpn': network.vpn,
                    'vlan': int(network.vlan),
                    'site': site.abbr,
                    'site_id': int(site.id),
                    'host': int(host_id),
                    'endpoint': int(endpoint),
                    'node': cfg.endpoint_node(site, host_id, endpoint),
                    'address': cfg.cloud_address(network, site,
                                                 host_id, endpoint),
                })
    return endpoints


def build_probe_pairs(endpoints, bidirectional=True):
    """Build directed same-slice probe pairs across distinct cloud hosts."""
    by_slice = {}
    for endpoint in endpoints:
        by_slice.setdefault(int(endpoint['slice_id']), []).append(endpoint)
    probes = []
    for slice_id in sorted(by_slice):
        group = sorted(by_slice[slice_id],
                       key=lambda item: (int(item['site_id']),
                                         int(item['host']),
                                         int(item['endpoint'])))
        for left, right in combinations(group, 2):
            # 同一云主机 netns 内的两个地址不会经过接入/隧道路径。
            if left['node'] == right['node']:
                continue
            probes.append({'src': left, 'dst': right})
            if bidirectional:
                probes.append({'src': right, 'dst': left})
    return probes


def _aggregate(records):
    count = len(records)
    successful = sum(1 for item in records if item.get('success'))
    failed = count - successful
    losses = [float(item.get('loss_percent') or 0.0)
              for item in records]
    rtts = [float(item['rtt_avg_ms']) for item in records
            if item.get('rtt_avg_ms') is not None]
    max_rtts = [float(item['rtt_max_ms']) for item in records
                if item.get('rtt_max_ms') is not None]
    return {
        'probes': count,
        'successful': successful,
        'failed': failed,
        'loss_percent_avg': (sum(losses) / count) if count else None,
        'rtt_avg_ms': (sum(rtts) / len(rtts)) if rtts else None,
        'rtt_max_ms': max(max_rtts) if max_rtts else None,
    }


def summarize_records(records):
    summary = _aggregate(records)
    by_slice = {}
    groups = {}
    for record in records:
        groups.setdefault(int(record['slice_id']), []).append(record)
    for slice_id in sorted(groups):
        by_slice[str(slice_id)] = _aggregate(groups[slice_id])
    summary['by_slice'] = by_slice
    return summary


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

class PingmeshController:
    """Run Pingmesh probe rounds against a started Mininet topology."""

    def __init__(self, net, cfg: ParallelConfig,
                 agent_dir=DEFAULT_AGENT_DIR):
        self.net = net
        self.cfg = cfg
        self.agent_dir = os.path.abspath(agent_dir)
        os.makedirs(self.agent_dir, exist_ok=True)
        self._agents = {}
        self._lock = threading.RLock()

    def _paths(self, node):
        return (os.path.join(self.agent_dir, '%s.sock' % node),
                os.path.join(self.agent_dir, '%s.pid' % node),
                os.path.join(self.agent_dir, '%s.log' % node))

    def _launch_agent(self, node):
        sock, pidfile, logfile = self._paths(node)
        agent_script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    'pingmesh_agent.py')
        host = self.net.get(node)
        if host is None:
            raise RuntimeError('找不到云主机节点: %s' % node)
        quoted = ('rm -f %s %s; nohup setsid python3 %s '
                  '--socket %s --pidfile %s --node %s '
                  '> %s 2>&1 < /dev/null &'
                  % (sock, pidfile, agent_script, sock, pidfile, node,
                     logfile))
        host.cmd(quoted)

    def ensure_agents(self, nodes, timeout=8.0):
        """Start endpoint agents on the requested cloud hosts and wait."""
        nodes = sorted(set(nodes))
        with self._lock:
            missing = [node for node in nodes
                       if not (node in self._agents
                               and os.path.exists(self._paths(node)[0]))]
            for node in missing:
                self._launch_agent(node)
            deadline = time.time() + timeout
            while True:
                pending = [node for node in nodes
                           if not os.path.exists(self._paths(node)[0])]
                if not pending:
                    break
                if time.time() >= deadline:
                    raise RuntimeError('Pingmesh agent 启动超时: %s'
                                       % ','.join(pending))
                time.sleep(0.05)
            for node in nodes:
                sock, pidfile, logfile = self._paths(node)
                self._agents[node] = {'socket': sock, 'pidfile': pidfile,
                                      'log': logfile}

    def _agent_socket(self, node, timeout=15.0):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self._paths(node)[0])
        return sock

    def _request(self, node, payload, timeout=15.0):
        self.ensure_agents([node])
        sock = self._agent_socket(node, timeout=timeout)
        try:
            sock.sendall((json.dumps(payload, ensure_ascii=False) + '\n')
                         .encode('utf-8'))
            data = b''
            while not data.endswith(b'\n'):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        finally:
            sock.close()
        if not data:
            raise RuntimeError('agent %s 没有返回数据' % node)
        return json.loads(data.decode('utf-8'))

    def stop_agents(self):
        with self._lock:
            for node, info in list(self._agents.items()):
                sock, pidfile, logfile = (info['socket'], info['pidfile'],
                                          info['log'])
                pid = None
                try:
                    with open(pidfile, encoding='utf-8') as handle:
                        pid = int(handle.read().strip())
                except (OSError, ValueError):
                    pid = None
                host = self.net.get(node)
                if host is not None and pid is not None:
                    host.cmd('kill %d 2>/dev/null || true' % pid)
                for path in (sock, pidfile, logfile):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
            self._agents.clear()

    def _run_one(self, probe, options, round_id):
        src = probe['src']
        dst = probe['dst']
        payload = {
            'cmd': 'probe',
            'src': src['address'],
            'dst': dst['address'],
            'count': int(options['count']),
            'interval': float(options['interval']),
            'timeout': float(options['timeout']),
        }
        started = time.time()
        response = None
        error = None
        for attempt in range(3):
            try:
                response = self._request(
                    src['node'], payload,
                    timeout=max(8.0, int(options['count'])
                                * (float(options['interval'])
                                   + float(options['timeout'])) + 5.0))
                if (not response.get('ok')
                        and 'Cannot assign requested address' in
                        str(response.get('error', ''))):
                    time.sleep(0.7)
                    continue
                break
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                if attempt < 2:
                    with self._lock:
                        self._agents.pop(src['node'], None)
                    time.sleep(0.3)
        duration_ms = (time.time() - started) * 1000.0
        if response is None:
            response = parse_ping_result(error or 'agent communication failed',
                                         count=int(options['count']))
        record = {
            'round': int(round_id),
            'timestamp': time.time(),
            'probe_id': '%d:%s/%d/%d->%s/%d/%d' % (
                src['slice_id'], src['site'], src['host'], src['endpoint'],
                dst['site'], dst['host'], dst['endpoint']),
            'slice_id': src['slice_id'],
            'vpn': src['vpn'],
            'src_site': src['site'],
            'src_host': src['host'],
            'src_endpoint': src['endpoint'],
            'src_address': src['address'],
            'src_node': src['node'],
            'dst_site': dst['site'],
            'dst_host': dst['host'],
            'dst_endpoint': dst['endpoint'],
            'dst_address': dst['address'],
            'dst_node': dst['node'],
            'sent': int(response.get('sent') or 0),
            'received': int(response.get('received') or 0),
            'loss_percent': float(response.get('loss_percent') or 0.0),
            'success': bool(response.get('ok') and
                            int(response.get('received') or 0) > 0),
            'rtt_min_ms': response.get('rtt_min_ms'),
            'rtt_avg_ms': response.get('rtt_avg_ms'),
            'rtt_max_ms': response.get('rtt_max_ms'),
            'duration_ms': round(duration_ms, 3),
            'error': response.get('error') or error,
        }
        return record

    def run_round(self, round_id=1, slices=None, scope='site',
                  count=3, interval=0.2, timeout=1.0, workers=16,
                  bidirectional=True):
        endpoints = discover_endpoints(self.cfg, slices=slices, scope=scope)
        probes = build_probe_pairs(endpoints, bidirectional=bidirectional)
        if not probes:
            return []
        source_nodes = sorted({probe['src']['node'] for probe in probes})
        self.ensure_agents(source_nodes)
        options = {'count': count, 'interval': interval, 'timeout': timeout}
        workers = max(1, min(int(workers), len(probes)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._run_one, probe, options, round_id)
                       for probe in probes]
            return [future.result() for future in futures]

    def status(self):
        with self._lock:
            return {
                'agents': sorted(self._agents),
                'agent_count': len(self._agents),
                'endpoints_site': len(discover_endpoints(
                    self.cfg, scope='site')),
                'endpoints_all': len(discover_endpoints(
                    self.cfg, scope='endpoint')),
            }


# ---------------------------------------------------------------------------
# Unix-socket service (optional inside parallel_net.py)
# ---------------------------------------------------------------------------

class PingmeshServiceError(RuntimeError):
    pass


class PingmeshService:
    """Socket-exposed Pingmesh controller for a running topology."""

    def __init__(self, net, cfg: ParallelConfig):
        self.net = net
        self.cfg = cfg
        self.controller = PingmeshController(net, cfg)
        self.records = []
        self.round_count = 0
        self.lock = threading.RLock()
        self.round_lock = threading.Lock()
        self.periodic_thread = None
        self.periodic_stop = None
        self.periodic_config = None
        self.last_error = None

    def _options(self, payload):
        value = payload.get('slices')
        if isinstance(value, list) and not value:
            value = None
        bidirectional = payload.get('bidirectional', True)
        if isinstance(bidirectional, str):
            bidirectional = bidirectional.lower() not in ('false', '0', 'no')
        return {
            'slices': value,
            'scope': payload.get('scope', 'site'),
            'count': int(payload.get('count', 3)),
            'interval': float(payload.get('interval', 0.2)),
            'timeout': float(payload.get('timeout', 1.0)),
            'workers': int(payload.get('workers', 16)),
            'bidirectional': bool(bidirectional),
        }

    def _run_round(self, options):
        # 与 slice_agent / EVPN agent 共用控制锁，避免探测到半删除的切片。
        with CONTROL_LOCK:
            with self.round_lock:
                with self.lock:
                    next_round = self.round_count + 1
                records = self.controller.run_round(round_id=next_round,
                                                    **options)
                with self.lock:
                    self.records.extend(records)
                    self.round_count = next_round
                return records

    def handle(self, request):
        if not isinstance(request, dict):
            raise PingmeshServiceError('请求必须是 JSON 对象')
        cmd = str(request.get('cmd', ''))
        if cmd == 'status':
            with self.lock:
                records = len(self.records)
                rounds = self.round_count
                periodic_running = bool(
                    self.periodic_thread is not None
                    and self.periodic_thread.is_alive())
                periodic = self.periodic_config if periodic_running else None
            status = self.controller.status()
            status.update({
                'slices': len(self.cfg.networks),
                'rounds': rounds,
                'records': records,
                'periodic_running': periodic_running,
                'periodic': periodic,
                'last_error': self.last_error,
            })
            return status
        if cmd == 'endpoints':
            options = self._options(request)
            endpoints = discover_endpoints(self.cfg,
                                           slices=options['slices'],
                                           scope=options['scope'])
            probes = build_probe_pairs(
                endpoints, bidirectional=options['bidirectional'])
            return {'scope': options['scope'],
                    'endpoints': endpoints, 'pairs': probes,
                    'endpoint_count': len(endpoints),
                    'pair_count': len(probes)}
        if cmd == 'run':
            options = self._options(request)
            started = time.time()
            records = self._run_round(options)
            result = {
                'round': self.round_count,
                'probes': len(records),
                'elapsed_ms': round((time.time() - started) * 1000.0, 2),
                'summary': summarize_records(records),
            }
            if request.get('include_records'):
                result['records'] = records
            return result
        if cmd == 'start':
            with self.lock:
                if (self.periodic_thread is not None
                        and self.periodic_thread.is_alive()):
                    raise PingmeshServiceError('周期探测已经在运行')
                options = self._options(request)
                interval = float(request.get('interval_seconds', 5.0))
                rounds = int(request.get('rounds', 0))
                stop_event = threading.Event()
                self.periodic_stop = stop_event
                self.periodic_config = {
                    'interval_seconds': interval,
                    'rounds_target': rounds,
                    'slices': options['slices'],
                    'scope': options['scope'],
                }
                self.last_error = None

                def loop():
                    done = 0
                    while (not stop_event.is_set()
                           and (rounds <= 0 or done < rounds)):
                        started = time.time()
                        try:
                            self._run_round(options)
                            self.last_error = None
                        except Exception as exc:  # noqa: BLE001
                            self.last_error = str(exc)
                        done += 1
                        delay = max(0.0, interval - (time.time() - started))
                        stop_event.wait(delay)

                thread = threading.Thread(target=loop,
                                          name='pingmesh-periodic',
                                          daemon=True)
                self.periodic_thread = thread
                thread.start()
            return {'started': True, 'config': self.periodic_config}
        if cmd == 'stop':
            thread = self.periodic_thread
            stop_event = self.periodic_stop
            if stop_event is not None:
                stop_event.set()
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)
            return {'stopped': True}
        if cmd == 'results':
            with self.lock:
                all_records = list(self.records)
                rounds = self.round_count
            records = all_records
            limit = request.get('limit')
            if limit is not None:
                limit = int(limit)
                if limit > 0:
                    records = all_records[-limit:]
            return {'rounds': rounds, 'total': len(all_records),
                    'records': records,
                    'summary': summarize_records(all_records)}
        raise PingmeshServiceError('未知命令: %s' % cmd)

    def shutdown(self):
        try:
            self.handle({'cmd': 'stop'})
        except Exception:
            pass
        self.controller.stop_agents()


class _PingmeshUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, service):
        self.service = service
        super().__init__(path, _PingmeshHandler)


class _PingmeshHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        try:
            request = json.loads(line.decode('utf-8'))
            result = self.server.service.handle(request)
            response = {'ok': True, 'result': result}
        except Exception as exc:  # noqa: BLE001
            response = {'ok': False, 'error': str(exc)}
        self.wfile.write((json.dumps(response, ensure_ascii=False) + '\n')
                         .encode('utf-8'))


def start_pingmesh_service(net, cfg, socket_path=DEFAULT_PINGMESH_SOCKET):
    service = PingmeshService(net, cfg)
    path = os.path.abspath(socket_path)
    if os.path.exists(path):
        os.unlink(path)
    server = _PingmeshUnixServer(path, service)
    os.chmod(path, 0o666)
    thread = threading.Thread(target=server.serve_forever,
                              name='parallel-pingmesh', daemon=True)
    thread.start()
    service.server = server
    service.thread = thread
    service.socket_path = path
    return service


def stop_pingmesh_service(service):
    if service is None:
        return
    service.shutdown()
    server = getattr(service, 'server', None)
    if server is not None:
        server.shutdown()
        server.server_close()
    path = getattr(service, 'socket_path', None)
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass
