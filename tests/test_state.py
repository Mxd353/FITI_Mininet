#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for runtime state snapshot / TE delta recovery (no root)."""

import json
import os
import tempfile
import unittest

from parallel.config import (Network, TePath, VLAN_OFFSET, load_config)
from parallel.state import load_state, restore_te_paths, save_state

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class StateTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, 'configs', 'parallel-min.json'),
                  encoding='utf-8') as handle:
            raw = json.load(handle)
        raw['fiti_topology'] = os.path.join(ROOT, 'configs', 'fiti.json')
        handle = tempfile.NamedTemporaryFile(
            'w', suffix='.json', delete=False, encoding='utf-8')
        try:
            json.dump(raw, handle, ensure_ascii=False, indent=2)
        finally:
            handle.close()
        self.config_path = handle.name
        self.addCleanup(os.unlink, self.config_path)
        self.state_path = tempfile.mktemp(
            suffix='.state.json', dir=os.path.dirname(self.config_path))
        self.addCleanup(lambda: os.path.exists(self.state_path)
                        and os.unlink(self.state_path))

    def test_te_path_delta_roundtrip(self):
        cfg = load_config(self.config_path)
        # 删除配置中的切片1 TE，新增切片1 bj->tjn TE
        cfg.te_paths = [p for p in cfg.te_paths
                        if not (p.network == 1 and p.src == 'bj'
                                and p.dst == 'sh')]
        cfg.te_paths.append(TePath(network=1, src='bj', dst='tjn',
                                   via='zhz'))
        save_state(self.state_path, cfg)
        state = load_state(self.state_path)
        self.assertEqual(len(state['te_paths_added']), 1)
        self.assertEqual(len(state['te_paths_removed']), 1)
        self.assertEqual(state['ephemeral_slices'], [])

        fresh = load_config(self.config_path)
        restore_te_paths(fresh, self.state_path)
        tuples = [(p.network, p.src, p.dst, p.via) for p in fresh.te_paths]
        self.assertNotIn((1, 'bj', 'sh', 'zhz'), tuples)
        self.assertIn((1, 'bj', 'tjn', 'zhz'), tuples)

    def test_ephemeral_slice_snapshot(self):
        cfg = load_config(self.config_path)
        cfg.networks.append(Network(id=60, vpn='l2',
                                    vlan=60 + VLAN_OFFSET,
                                    sites=('bj', 'sh')))
        save_state(self.state_path, cfg)
        state = load_state(self.state_path)
        self.assertEqual(len(state['ephemeral_slices']), 1)
        self.assertEqual(state['ephemeral_slices'][0]['id'], 60)
        self.assertEqual(state['ephemeral_slices'][0]['sites'],
                         ['bj', 'sh'])
        # 配置里的切片不是 ephemeral
        self.assertNotIn(1, [x['id'] for x in state['ephemeral_slices']])

    def test_restore_ignores_invalid_te(self):
        cfg = load_config(self.config_path)
        state_dir = os.path.dirname(self.state_path)
        payload = {
            'version': 1,
            'ephemeral_slices': [],
            'te_paths_added': [
                {'network': 1, 'src': 'bj', 'dst': 'sh', 'via': 'nope'},
                {'network': 1, 'src': 'bj', 'dst': 'sh', 'via': 'chq'},
            ],
            'te_paths_removed': [],
        }
        with open(self.state_path, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle)
        fresh = load_config(self.config_path)
        before = len(fresh.te_paths)
        restored = restore_te_paths(fresh, self.state_path)
        self.assertEqual(restored, 0)
        self.assertEqual(len(fresh.te_paths), before)


if __name__ == '__main__':
    unittest.main()
