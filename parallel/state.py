#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Runtime control-plane state snapshot / recovery.

State file stores the delta against the config JSON:

* ``ephemeral_slices``: active slices not present in config ``networks``;
* ``te_paths_added`` / ``te_paths_removed``: runtime TE path delta relative
  to config ``te_paths``.

On startup ``restore_te_paths`` is called before building the topology so
static installation already honors runtime TE paths; ephemeral slices are
hot-added after the topology is up.
"""

from __future__ import annotations

import json
import os
import tempfile

from parallel.config import (MAX_SLICE_ID, ParallelConfig, TePath,
                             config_network_ids)

STATE_VERSION = 1


def _te_tuple(path):
    return (int(path.network), str(path.src), str(path.dst), str(path.via))


def _config_te_tuples(path):
    try:
        with open(path, encoding='utf-8') as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return set()
    result = set()
    for item in raw.get('te_paths') or []:
        if not isinstance(item, dict):
            continue
        try:
            result.add((int(item['network']), str(item['src']),
                        str(item['dst']), str(item['via'])))
        except (KeyError, TypeError, ValueError):
            continue
    return result


def load_state(path):
    if not path:
        return {}
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_atomic(path, data):
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.parallel-state-',
                               suffix='.tmp', text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_state(path, cfg: ParallelConfig):
    if not path:
        return
    config_ids = config_network_ids(cfg.path)
    ephemeral = [
        {'id': int(item.id), 'vpn': item.vpn,
         'sites': list(item.sites)}
        for item in cfg.networks
        if int(item.id) not in config_ids
    ]
    current = {_te_tuple(item) for item in cfg.te_paths}
    configured = _config_te_tuples(cfg.path)
    added = sorted(current - configured)
    removed = sorted(configured - current)
    data = {
        'version': STATE_VERSION,
        'config': os.path.abspath(cfg.path),
        'ephemeral_slices': ephemeral,
        'te_paths_added': [
            {'network': n, 'src': s, 'dst': d, 'via': v}
            for n, s, d, v in added
        ],
        'te_paths_removed': [
            {'network': n, 'src': s, 'dst': d, 'via': v}
            for n, s, d, v in removed
        ],
    }
    _write_atomic(path, data)


def restore_te_paths(cfg: ParallelConfig, path):
    """Apply runtime TE-path delta to ``cfg.te_paths`` before topology build."""
    state = load_state(path)
    if not state:
        return 0
    known = {site.abbr for site in cfg.sites}
    removed = set()
    for item in state.get('te_paths_removed') or []:
        if not isinstance(item, dict):
            continue
        try:
            removed.add((int(item['network']), str(item['src']),
                         str(item['dst']), str(item['via'])))
        except (KeyError, TypeError, ValueError):
            continue
    cfg.te_paths = [item for item in cfg.te_paths
                    if _te_tuple(item) not in removed]
    existing = {_te_tuple(item) for item in cfg.te_paths}
    networks = {int(net.id): net for net in cfg.networks}
    restored = 0
    for item in state.get('te_paths_added') or []:
        if not isinstance(item, dict):
            continue
        try:
            network_id = int(item['network'])
            src = str(item['src'])
            dst = str(item['dst'])
            via = str(item['via'])
        except (KeyError, TypeError, ValueError):
            continue
        if not 1 <= network_id <= MAX_SLICE_ID:
            continue
        if src not in known or dst not in known or via not in known:
            continue
        if via in (src, dst):
            continue
        network = networks.get(network_id)
        if network is not None:
            if network.vpn != 'l3':
                continue
            if src not in network.sites or dst not in network.sites:
                continue
        key = (network_id, src, dst, via)
        if key in existing:
            continue
        if any(int(item.network) == network_id and item.src == src
               and item.dst == dst for item in cfg.te_paths):
            continue
        cfg.te_paths.append(TePath(network=network_id, src=src,
                                   dst=dst, via=via))
        existing.add(key)
        restored += 1
    return restored


def restore_ephemeral_slices(net, cfg: ParallelConfig, path):
    """Hot-add ephemeral slices recorded in state after topology is built."""
    state = load_state(path)
    items = state.get('ephemeral_slices') or []
    if not items:
        return [], []
    from parallel.control import _port_maps, _site_macs
    from parallel.hotplug import add_slice
    from parallel.p4 import runtime_names
    names = runtime_names(cfg.p4_json)
    switch_ports = _port_maps(net, cfg)
    macs = _site_macs(net, cfg)
    existing = {int(item.id) for item in cfg.networks}
    restored, errors = [], []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        try:
            slice_id = int(raw['id'])
            vpn = str(raw.get('vpn', 'l3'))
            sites = [str(item) for item in raw.get('sites') or []]
        except (KeyError, TypeError, ValueError) as exc:
            errors.append({'item': raw, 'error': str(exc)})
            continue
        if slice_id in existing:
            continue
        try:
            network = add_slice(net, cfg, slice_id, vpn, sites,
                                names=names, switch_ports=switch_ports,
                                macs=macs, persistent=False)
            existing.add(int(network.id))
            restored.append(int(network.id))
        except Exception as exc:  # noqa: BLE001
            errors.append({'id': slice_id, 'error': str(exc)})
    if not errors:
        save_state(path, cfg)
    return restored, errors
