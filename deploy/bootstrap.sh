#!/usr/bin/env bash
# 一次性部署：宿主机初始化 + 构建镜像 + 启动容器 + 自检
#
# 用法：sudo bash deploy/bootstrap.sh
# 幂等：重复执行会跳到已有的容器（先 deploy/run.sh down）
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "需要 root：sudo bash $0" >&2; exit 1; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$ROOT/.." && pwd)"
IMAGE="${IMAGE:-fiti-p4:2026-11}"
CONTAINER="${CONTAINER:-fiti-1}"

echo "== 1/4 宿主机初始化"
bash "$ROOT/setup-host.sh"

echo "== 2/4 检查镜像 $IMAGE"
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "   镜像已存在，跳过构建（要重建请先 docker rmi $IMAGE）"
else
    echo "   开始构建（首次约 5-20 分钟，取决于网络）"
    docker build -t "$IMAGE" "$ROOT"
fi

echo "== 3/4 启动容器 $CONTAINER（挂载 $REPO -> /work）"
if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    echo "   容器已存在，先删除"
    docker rm -f "$CONTAINER" >/dev/null
fi
WORKDIR="$REPO" IMAGE="$IMAGE" CONTAINER="$CONTAINER" bash "$ROOT/run.sh" up

echo "== 4/4 自检"
docker exec "$CONTAINER" bash -lc '
  set -e
  for c in p4c-bm2-ss simple_switch simple_switch_CLI ovs-vsctl mn python3; do
    printf "  %-18s %s\n" "$c" "$(command -v $c)"
  done
  ovs-vsctl show >/dev/null && echo "  OVS: OK"
  ip netns add __probe && ip netns del __probe && echo "  netns: OK"
  ls /work/configs/parallel-min.json >/dev/null && echo "  repo: OK (/work)"
'

echo
echo "完成。进入容器："
echo "  docker exec -it $CONTAINER bash"
echo "  cd /work && make parallel-p4 && make test && make verify-min"
