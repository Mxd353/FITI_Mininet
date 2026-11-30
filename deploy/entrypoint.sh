#!/usr/bin/env bash
# 容器入口：启动容器自己的 OVS（ovsdb + vswitchd），再执行用户命令。
#
# 为什么在容器里起 OVS：仿真用的 S1/S2 是 OVS 桥，名字固定（S1_bj 等）。
# 放在容器自己的 netns 里，多个容器/多个实验之间不会撞名。
set -euo pipefail

mkdir -p /var/run/openvswitch /var/log/openvswitch

if ! pgrep -x ovs-vswitchd >/dev/null 2>&1; then
    # 优先用发行版 init 脚本；失败再退回 ovs-ctl
    /etc/init.d/openvswitch-switch start >/dev/null 2>&1 \
        || /usr/share/openvswitch/scripts/ovs-ctl start --system-id=random >/dev/null 2>&1 \
        || true
fi

if pgrep -x ovs-vswitchd >/dev/null 2>&1; then
    ovs-vsctl --timeout=5 show >/dev/null 2>&1 \
        || echo "警告：ovs-vswitchd 已启动但 ovs-vsctl 不可用" >&2
else
    echo "警告：容器内 OVS 未启动，请手动执行 /etc/init.d/openvswitch-switch start" >&2
fi

exec "$@"
