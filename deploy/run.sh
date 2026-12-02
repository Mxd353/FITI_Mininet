#!/usr/bin/env bash
# FITI 仿真的容器管理：build / up / shell / down / status / logs
#
# 环境变量（都有默认值）：
#   IMAGE     镜像名            fiti-p4:2026-11
#   CONTAINER 容器名            fiti-1
#   WORKDIR   宿主机仓库路径    $HOME/workspace/FITI_Mininet
#   CPUS      CPU 上限（核）    （空 = 不限制）
#   MEMORY    内存上限          （空 = 不限制；内核 netdev 内存也计入 cgroup，设小会 OOM）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${IMAGE:-fiti-p4:2026-11}"
CONTAINER="${CONTAINER:-fiti-1}"
WORKDIR="${WORKDIR:-$(cd "$ROOT/.." && pwd)}"
CPUS="${CPUS:-}"
MEMORY="${MEMORY:-}"

usage() {
    cat <<EOF
用法: bash deploy/run.sh <命令>

  build    构建镜像（$IMAGE）
  up       启动容器（$CONTAINER），挂载 $WORKDIR -> /work
  shell    进入容器
  exec CMD 在容器里执行命令
  status   容器与镜像状态
  logs     跟随容器日志
  down     停止并删除容器（不删镜像）

环境变量: IMAGE CONTAINER WORKDIR CPUS MEMORY
EOF
}

require_docker() {
    command -v docker >/dev/null 2>&1 || { echo "未安装 docker，先跑 sudo bash deploy/setup-host.sh" >&2; exit 1; }
    docker info >/dev/null 2>&1 || { echo "docker 守护进程不可用" >&2; exit 1; }
}

cmd_build() {
    require_docker
    docker build -t "$IMAGE" "$ROOT"
}

cmd_up() {
    require_docker
    [ -d "$WORKDIR" ] || { echo "仓库路径不存在: $WORKDIR" >&2; exit 1; }
    if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        echo "容器 $CONTAINER 已存在，先 down 或换个 CONTAINER 名" >&2
        exit 1
    fi
    # 挂载 /lib/modules：容器内 modprobe（如 openvswitch）才能用宿主模块
    # --network=none：仿真自己建 netns/OVS，不需要 Docker 的桥网络，
    # 同时绕开 docker0 半损坏/与宿主 OVS 冲突的问题
    # --init：用 tini 做 PID 1。容器默认 PID 1 是 sleep，不回收子进程，
    # 仿真被 KILL 后 simple_switch 会变成僵尸并一直累积（只能重启容器清掉）
    local opts=(--init --privileged --network=none --ulimit nofile=65535:65535 --shm-size=2g
                -v /lib/modules:/lib/modules:ro
                -v "$WORKDIR:/work" -w /work --name "$CONTAINER")
    [ -n "$CPUS" ] && opts+=(--cpus "$CPUS")
    [ -n "$MEMORY" ] && opts+=(--memory "$MEMORY")
    # 不要加 --network=host：会丢掉 OVS 桥/netns 的隔离
    docker run -d "${opts[@]}" "$IMAGE" sleep infinity
    echo "已启动 $CONTAINER（挂载 $WORKDIR -> /work）"
    for _ in $(seq 1 20); do
        docker exec "$CONTAINER" ovs-vsctl show >/dev/null 2>&1 && break
        sleep 0.5
    done
    docker exec "$CONTAINER" ovs-vsctl show >/dev/null 2>&1 \
        && echo "容器内 OVS: OK" || echo "容器内 OVS: 未就绪（进容器后检查）"
}

cmd_shell() {
    require_docker
    docker exec -it "$CONTAINER" bash
}

cmd_exec() {
    require_docker
    docker exec -it "$CONTAINER" "$@"
}

cmd_status() {
    require_docker
    echo "== 镜像"; docker images "$IMAGE" --format '  {{.Repository}}:{{.Tag}}  {{.Size}}  {{.CreatedSince}}'
    echo "== 容器"; docker ps -a --filter "name=$CONTAINER" --format '  {{.Names}}  {{.Status}}  {{.Image}}'
}

cmd_down() {
    require_docker
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
    echo "已删除 $CONTAINER"
}

case "${1:-}" in
    build)  cmd_build ;;
    up)     cmd_up ;;
    shell)  cmd_shell ;;
    exec)   shift; cmd_exec "$@" ;;
    status) cmd_status ;;
    logs)   docker logs -f "${CONTAINER}" ;;
    down)   cmd_down ;;
    *)      usage ;;
esac
