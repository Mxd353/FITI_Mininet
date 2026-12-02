# 服务器部署方案（Docker）

## 结论

**一套镜像 + 一个宿主机初始化脚本 + 一个容器管理脚本**。镜像负责"软件版本可复现"，
宿主机脚本负责"内核参数和限额"，两者分开，换机器时才不会漏。

```text
宿主机（Ubuntu 22.04 / 内核 5.15）
│
├── sudo bash deploy/setup-host.sh     # 一次性：模块 + sysctl + limits + docker
│
├── docker build -t fiti-p4:2026-11 deploy/
│
└── docker run --privileged ...        # 容器 = 一次实验（自己的 netns / OVS / thrift 端口）
     └── /work  ← 宿主机仓库（bind mount，不在镜像里）
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `deploy/Dockerfile` | Ubuntu 22.04 + p4c + bmv2 + OVS + Mininet（构建期自检工具链） |
| `deploy/entrypoint.sh` | 容器启动时拉起容器内的 OVS（ovsdb + vswitchd） |
| `deploy/setup-host.sh` | 宿主机：内核模块、sysctl（gc_thresh3 等）、文件句柄、安装 docker |
| `deploy/run.sh` | `build / up / shell / exec / status / logs / down` |
| `deploy/docker-compose.yml` | 单机快速起，多机改 `CONTAINER_NAME` / `WORKDIR` |

## 一次性准备

```bash
# 1) 快照（这块盘 10 月出过写 I/O 错误，长跑前先打快照）

# 2) 宿主机初始化
git clone <仓库地址> ~/workspace/FITI_Mininet
cd ~/workspace/FITI_Mininet
sudo bash deploy/setup-host.sh

# 3) 构建镜像（约 5-10 分钟，取决于网络）
bash deploy/run.sh build

# 4) 起容器
bash deploy/run.sh up
```

## 日常操作

```bash
bash deploy/run.sh shell          # 进容器
bash deploy/run.sh status         # 镜像/容器状态
bash deploy/run.sh down           # 停止并删除容器

# 容器内
cd /work
make parallel-p4 && make test
make verify-min                   # 4 站点，41 条
make verify-full                  # 41 站点

# 长任务
tmux new -s fiti
make parallel-run-no-cli
make parallel-stop
```

## 资源上限（41 站点 × 2 PM × 2 端点）

| 切片数 | 内核内存 | 估计时间 | 建议 `MEMORY` |
| --- | --- | --- | --- |
| 4（现成配置） | ~2 GB | 分钟级 | 不设 |
| 400 | ~20 GB | ~2.4 h | 不设或 `-e MEMORY=48g` |
| 2048 | ~90 GB | ~12 h | **不设**（设小了会 OOM） |
| 4000 | ~172 GB | ~24 h | 内存不够，需 1 PM/站点或换机 |

> 关键：**内核为容器创建的 netdev 内存也计入容器 cgroup**。给 `--memory` 时必须按
> 上表留足，否则宿主机还有空余、容器却被 OOM 杀掉。

## 换机器 / 扩资源

```bash
# 老机器导出镜像（内网/离线场景）
docker save fiti-p4:2026-11 | gzip > fiti-p4-2026-11.tar.gz

# 新机器
sudo bash deploy/setup-host.sh
docker load < fiti-p4-2026-11.tar.gz
bash deploy/run.sh up
```

### 扩到多台（按站点分片）

| 步骤 | 做法 |
| --- | --- |
| 1 | 每台跑同样的 `setup-host.sh` + 同一镜像 |
| 2 | 配置文件里把站点分成 N 组，每组一个容器（`CONTAINER_NAME=fiti-<组>`） |
| 3 | 站点间链路用 VXLAN/GRE 跨机打通（每台的 C 路由要能看到别组的 underlay） |
| 4 | EVPN agent 每台一个；SID/地址由同一个生成器分配，保证全局唯一 |

> 分布式的主要工作量在"跨机链路 + 配置分发"，不在镜像；镜像只保证每台的
> p4c/bmv2/OVS 版本一致。

## 目标机器没有外网时：本机构建 + 传镜像

Dockerfile 的构建需要访问 Ubuntu 源和 p4lang 源。如果目标机器出网受限：

```bash
# 在能上网的机器上构建（仓库需已同步过去）
docker build --network=host -t fiti-p4:2026-11 deploy/

# 传到目标机器
docker save fiti-p4:2026-11 | gzip -1 | ssh zgc 'gunzip | docker load'

# 目标机器上直接起容器（bootstrap 会跳过已存在的镜像）
sudo bash deploy/bootstrap.sh
```

基础镜像也可以从能上网的机器带过去：`docker save ubuntu:22.04 | ssh zgc 'docker load'`。

## 容器里必须有的几样东西（踩过的坑）

| 依赖 | 不加会怎样 |
| --- | --- |
| `ethtool` | `ethtool -K <if> tx off` 静默失败 → veth 校验和卸载没关，**HTTP/大包单向被丢**（实测 `http-l3vpn-bj-sh` 87s 超时 → 补上后 0.3s 通过） |
| `python3-yaml` | `verify/spec.py` 导入失败，`test_verify` 直接报 ImportError |
| `sudo` | `make verify-min` 走 `sudo python3 ...`，容器内缺 sudo 会失败 |
| `/lib/modules` 挂载 | 容器内 `modprobe openvswitch` 失败，OVS 建不了 bridge |
| `--network=none` | 避免 docker0 半损坏 / 与宿主 OVS 抢桥名；仿真自己建 netns |
| `--init` | 容器默认 PID 1 是 `sleep`，不回收子进程；仿真被 KILL 后 `simple_switch` 会变成僵尸并累积（实测 400 切片异常退出留下 28 个，只能重启容器清掉） |

## 与代码的关系

- **仓库挂载、不打进镜像**：改代码不用重建镜像；
- `build/`、`runs/`、`pcap/` 都在宿主机的工作目录里，随时可看；
- 镜像升级 = 换 tag（如 `fiti-p4:2027-02`），回滚 = 用旧 tag 起容器。

## 风险与对策

| 风险 | 对策 |
| --- | --- |
| `--privileged` 等于 root | 这台机器独占时接受；多人共用则每人一个容器并限制 `docker` 组 |
| 容器内改 sysctl 影响宿主 | sysctl 只在 `setup-host.sh` 里配，容器内不要动 |
| OVS 未启动导致 `mn` 失败 | 入口脚本自动拉起；`docker exec fiti-1 ovs-vsctl show` 可验证 |
| 桥名冲突 | 不要在容器间共享 netns；不要用 `--network=host` |
| 磁盘 I/O 历史问题 | 长跑前快照；`dmesg -T \| grep -i 'I/O error'` 观察 |

## 验收清单（部署完先跑这四条）

```bash
docker exec fiti-1 bash -lc 'for c in p4c-bm2-ss simple_switch ovs-vsctl mn; do command -v $c; done'
docker exec fiti-1 ovs-vsctl show
docker exec fiti-1 ip netns add probe && docker exec fiti-1 ip netns del probe
docker exec fiti-1 bash -lc 'cd /work && make test && make verify-min'
```
