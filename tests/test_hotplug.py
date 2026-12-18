#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for hotplug slice validation (no root required)."""

import os
import unittest
from dataclasses import replace

from parallel.config import Network, load_config
from parallel.hotplug import (HotplugError, slice_usage, validate_slice)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _config():
    return load_config(os.path.join(ROOT, 'configs', 'parallel-min.json'))


class HotplugValidateTest(unittest.TestCase):
    def setUp(self):
        self.cfg = _config()

    def test_valid_slice(self):
        network = validate_slice(self.cfg, 21, 'l3', ['bj', 'sh'])
        self.assertEqual(network.id, 21)
        self.assertEqual(network.vpn, 'l3')
        self.assertEqual(network.vlan, 3521)
        self.assertEqual(network.sites, ('bj', 'sh'))

    def test_duplicate_id(self):
        with self.assertRaises(HotplugError):
            validate_slice(self.cfg, 1, 'l3', ['bj'])

    def test_id_range(self):
        for bad in (0, 401):
            with self.assertRaises(HotplugError):
                validate_slice(self.cfg, bad, 'l3', ['bj'])

    def test_unknown_site(self):
        with self.assertRaises(HotplugError):
            validate_slice(self.cfg, 21, 'l3', ['nope'])

    def test_empty_sites(self):
        with self.assertRaises(HotplugError):
            validate_slice(self.cfg, 21, 'l3', [])

    def test_bad_vpn(self):
        with self.assertRaises(HotplugError):
            validate_slice(self.cfg, 21, 'l4', ['bj'])

    def test_l2_capacity(self):
        sites = tuple(site.abbr for site in self.cfg.sites)
        # 314 个已有 L2 切片 + 新增 1 个 = 315：l2_rep_sid = 315 * 13 = 4095
        fake314 = replace(self.cfg, networks=[
            Network(id=i, vpn='l2', vlan=i + 3500, sites=sites)
            for i in range(1, 315)])
        network = validate_slice(fake314, 315, 'l2', list(sites))
        self.assertEqual(network.id, 315)
        # 315 个已有 + 新增 1 个 = 316：4108 > 4096，必须拒绝
        fake315 = replace(self.cfg, networks=[
            Network(id=i, vpn='l2', vlan=i + 3500, sites=sites)
            for i in range(1, 316)])
        with self.assertRaises(HotplugError) as ctx:
            validate_slice(fake315, 316, 'l2', list(sites))
        self.assertIn('l2_rep_sid', str(ctx.exception))

    def test_usage_matches_measured(self):
        usage = slice_usage(self.cfg)
        self.assertEqual(usage['l3_fib'], 330)
        self.assertEqual(usage['l2_tunnel'], 520)
        self.assertEqual(usage['l2_rep_sid'], 130)
        self.assertEqual(usage['vrf_map'], 140)


if __name__ == '__main__':
    unittest.main()
