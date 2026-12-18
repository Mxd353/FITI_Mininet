#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for config validation."""

import json
import os
import tempfile
import unittest

from parallel.config import IFNAME_MAX, load_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _path(*parts):
    return os.path.join(ROOT, *parts)


class IfnameLengthTest(unittest.TestCase):
    def _config(self, abbr):
        with open(_path('configs', 'parallel-min.json'),
                  encoding='utf-8') as handle:
            raw = json.load(handle)
        raw['sites'][0]['abbr'] = abbr
        raw.pop('te_paths', None)
        raw['fiti_topology'] = _path('configs', 'fiti.json')
        for network in raw['networks']:
            network['sites'] = [abbr if item == 'bj' else item
                                for item in network['sites']]
        handle = tempfile.NamedTemporaryFile(
            'w', suffix='.json', delete=False, encoding='utf-8')
        try:
            json.dump(raw, handle)
        finally:
            handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_long_abbr_is_rejected(self):
        # cl_tongji_1-eth0 超过 15 字节，Mininet 建 veth 时会失败
        with self.assertRaises(ValueError) as ctx:
            load_config(self._config('tongji'))
        self.assertIn('接口名', str(ctx.exception))

    def test_four_letter_abbr_is_accepted(self):
        cfg = load_config(self._config('bupt'))
        self.assertEqual(cfg.sites[0].abbr, 'bupt')

    def test_endpoint_mtu_range(self):
        raw = json.loads(open(_path('configs', 'parallel-min.json'),
                              encoding='utf-8').read())
        for bad in (0, 575, 1501):
            raw['endpoint_mtu'] = bad
            handle = tempfile.NamedTemporaryFile(
                'w', suffix='.json', delete=False, encoding='utf-8')
            try:
                json.dump(raw, handle)
            finally:
                handle.close()
            self.addCleanup(os.unlink, handle.name)
            with self.assertRaises(ValueError):
                load_config(handle.name)

    def test_te_waypoint_can_be_nonmember(self):
        cfg = load_config(_path('configs', 'parallel-min.json'))
        network = cfg.network(2)
        self.assertNotIn('chq', network.sites)
        via = cfg.te_via(network, cfg.site('bj'), cfg.site('sh'))
        self.assertEqual(via.abbr, 'chq')
        self.assertEqual([site.abbr for site in cfg.te_waypoints(network)],
                         ['chq'])
        # 尚未启动的切片也可以预先登记 TE 路径
        self.assertTrue(any(path.network == 25 for path in cfg.te_paths))

    def test_real_configs_fit(self):
        for name in ('parallel.json', 'parallel-min.json'):
            cfg = load_config(_path('configs', name))
            for site in cfg.sites:
                self.assertLessEqual(
                    len('cl_%s_1-eth0' % site.abbr), IFNAME_MAX, site.abbr)
            self.assertEqual(cfg.endpoint_mtu, 1400)


if __name__ == '__main__':
    unittest.main()
