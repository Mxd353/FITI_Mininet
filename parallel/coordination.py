#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared control-plane lock for hotplug, EVPN and Pingmesh agents."""

from __future__ import annotations

import threading

#: All control-plane mutations and Pingmesh probe rounds take this lock so a
#: probe round never observes a half-deleted slice and EVPN updates cannot
#: race with slice add/del.
CONTROL_LOCK = threading.RLock()
