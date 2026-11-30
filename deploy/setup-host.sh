#!/usr/bin/env bash
# 宿主机一次性初始化：内核模块、sysctl、文件句柄、Docker。
#
# 用法：sudo bash deploy/setup-host.sh
# 这些设置是"每台宿主机"的，不能放进镜像（容器共享宿主内核）。
set -euo pipefail

# 避免 needrestart 在 apt 过程中弹交互框（libc/systemd 升级后会触发）
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_SUSPEND=1

if [ "$(id -u)" -ne 0 ]; then
    echo "请用 sudo 运行：sudo bash $0" >&2
    exit 1
fi

echo "== 1. 内核模块"
for m in openvswitch veth vxlan bridge vrf sch_netem act_csum cls_bpf 8021q; do
    if modinfo -n "$m" >/dev/null 2>&1; then
        modprobe "$m" 2>/dev/null || true
        echo "   $m: OK"
    else
        echo "   $m: 缺失（检查内核配置）" >&2
    fi
done

echo "== 2. sysctl"
cat >/etc/sysctl.d/99-fiti-parallel.conf <<'EOF'
# 大规模 netns/veth 场景：邻居表默认 1024 太小，会静默丢表项
net.ipv6.neigh.default.gc_thresh1 = 4096
net.ipv6.neigh.default.gc_thresh2 = 8192
net.ipv6.neigh.default.gc_thresh3 = 16384
net.ipv4.neigh.default.gc_thresh3 = 16384
fs.file-max = 2097152
# 大内存负载下让问题尽早暴露，而不是在 swap 里抖动
vm.swappiness = 10
EOF
sysctl --system >/dev/null
echo "   gc_thresh3 = $(sysctl -n net.ipv6.neigh.default.gc_thresh3)"

echo "== 3. 文件句柄"
cat >/etc/security/limits.d/99-fiti-parallel.conf <<'EOF'
*    soft nofile 65535
*    hard nofile 65535
root soft nofile 65535
root hard nofile 65535
EOF
echo "   已写入 limits.d（需要重新登录生效）"

echo "== 4. Docker"
if ! command -v docker >/dev/null 2>&1; then
    apt-get update
    apt-get install -y docker.io
fi
systemctl enable --now docker >/dev/null 2>&1 || true

# 让调用者（sudo 的那个用户）免 sudo 用 docker；重新登录后生效
TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ]; then
    usermod -aG docker "$TARGET_USER"
    echo "   已把 $TARGET_USER 加入 docker 组（重新登录后生效）"
fi

# systemd 不可靠时（daemon-reexec 失败等），回退为手动拉起 dockerd
if ! docker info >/dev/null 2>&1; then
    systemctl start docker >/dev/null 2>&1 || true
fi
if ! docker info >/dev/null 2>&1; then
    echo "   systemd 未能启动 docker，改为手动拉起 dockerd（日志 /var/log/dockerd.log）"
    nohup dockerd --host=unix:///var/run/docker.sock >/var/log/dockerd.log 2>&1 &
    for _ in $(seq 1 15); do
        docker info >/dev/null 2>&1 && break
        sleep 1
    done
fi

docker info >/dev/null 2>&1 && echo "   docker: $(docker --version)" \
    || { echo "   docker 不可用，检查 /var/log/dockerd.log" >&2; exit 1; }

echo
echo "完成。下一步："
echo "  docker build -t fiti-p4:2026-11 deploy/"
echo "  bash deploy/run.sh up"
