#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for Pingmesh endpoint discovery and probe parsing."""

import os
import unittest

from parallel.config import load_config
from parallel.pingmesh import (build_probe_pairs, discover_endpoints,
                               summarize_records)
from parallel.pingmesh_agent import parse_ping_result

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _config(name='parallel-min.json'):
    return load_config(os.path.join(ROOT, 'configs', name))


class PingParseTest(unittest.TestCase):
    def test_reachable(self):
        output = ('PING 240a:a806:1:2::10(240a:a806:1:2::10) 56 data bytes\n'
                  '64 bytes from 240a:a806:1:2::10: icmp_seq=1 ttl=64 '
                  'time=0.123 ms\n'
                  '--- 240a:a806:1:2::10 ping statistics ---\n'
                  '3 packets transmitted, 3 received, 0% packet loss, time 402ms\n'
                  'rtt min/avg/max/mdev = 0.123/0.456/0.789/0.111 ms')
        parsed = parse_ping_result(output, count=3)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['received'], 3)
        self.assertEqual(parsed['loss_percent'], 0.0)
        self.assertEqual(parsed['rtt_avg_ms'], 0.456)
        self.assertIsNone(parsed['error'])

    def test_loss(self):
        output = ('--- 240a:a806:1:2::10 ping statistics ---\n'
                  '3 packets transmitted, 1 received, 66.6667% packet loss, '
                  'time 2030ms\n'
                  'rtt min/avg/max/mdev = 0.200/0.200/0.200/0.000 ms')
        parsed = parse_ping_result(output, count=3)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['received'], 1)
        self.assertAlmostEqual(parsed['loss_percent'], 66.6667)

    def test_unreachable_and_dad(self):
        parsed = parse_ping_result(
            'ping6: connect: Network is unreachable', count=3)
        self.assertFalse(parsed['ok'])
        self.assertEqual(parsed['received'], 0)
        self.assertEqual(parsed['loss_percent'], 100.0)
        self.assertIn('unreachable', parsed['error'])
        parsed = parse_ping_result(
            'ping6: bind icmp socket: Cannot assign requested address',
            count=3)
        self.assertFalse(parsed['ok'])
        self.assertIn('Cannot assign', parsed['error'])


class EndpointDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.cfg = _config()

    def test_site_scope_pairs(self):
        endpoints = discover_endpoints(self.cfg, scope='site')
        self.assertEqual(len(endpoints), 71)
        by_addr = {item['address']: item for item in endpoints}
        self.assertIn('240a:a806:1:1::10', by_addr)
        self.assertIn('240a:a806:3:1::104', by_addr)
        probes = build_probe_pairs(endpoints, bidirectional=True)
        # 14 站点 20 切片的稀疏配置：71 个站点端点，127 对 × 2 方向
        self.assertEqual(len(probes), 254)
        for probe in probes[:10]:
            self.assertEqual(probe['src']['slice_id'],
                             probe['dst']['slice_id'])
            self.assertNotEqual(probe['src']['site'], probe['dst']['site'])

    def test_slice_filter_and_one_way(self):
        endpoints = discover_endpoints(self.cfg, slices='1,2,3',
                                       scope='site')
        self.assertEqual(len(endpoints), 10)
        probes = build_probe_pairs(endpoints, bidirectional=False)
        # C(5,2)+C(2,2)+C(3,2) = 10+1+3 = 14
        self.assertEqual(len(probes), 14)

    def test_endpoint_scope_skips_same_node(self):
        endpoints = discover_endpoints(self.cfg, slices=[1],
                                       scope='endpoint')
        self.assertEqual(len(endpoints), 5 * 2 * 2)
        probes = build_probe_pairs(endpoints, bidirectional=True)
        self.assertTrue(probes)
        for probe in probes:
            self.assertNotEqual(probe['src']['node'],
                                probe['dst']['node'])
            self.assertEqual(probe['src']['slice_id'],
                             probe['dst']['slice_id'])

    def test_summary(self):
        records = [
            {'slice_id': 1, 'success': True, 'loss_percent': 0.0,
             'rtt_avg_ms': 1.0, 'rtt_max_ms': 2.0},
            {'slice_id': 1, 'success': False, 'loss_percent': 100.0,
             'rtt_avg_ms': None, 'rtt_max_ms': None},
            {'slice_id': 3, 'success': True, 'loss_percent': 0.0,
             'rtt_avg_ms': 3.0, 'rtt_max_ms': 4.0},
        ]
        summary = summarize_records(records)
        self.assertEqual(summary['probes'], 3)
        self.assertEqual(summary['successful'], 2)
        self.assertEqual(summary['failed'], 1)
        self.assertAlmostEqual(summary['loss_percent_avg'], 33.333333,
                               places=5)
        self.assertEqual(summary['by_slice']['1']['probes'], 2)
        self.assertEqual(summary['by_slice']['3']['rtt_max_ms'], 4.0)


if __name__ == '__main__':
    unittest.main()
