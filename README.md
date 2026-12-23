# FITI 并行网络仿真

本分支只包含 **中关村主干网并行网络仿真**。

当前范围：

- 41 个站点；
- 每站点 `C/E/A/S1/S2` 和两台云服务器，每台两个 VM 端点（宿主机 bridge + VXLAN）；
- 4 个并行网络（2 个 L3VPN + 2 个 L2VPN）；
- 站点 PE（`E`）使用 BMv2/P4；
- 接入交换机（`S1`/`S2`）使用 OVS 二层交换；
- SRv6 L3VPN/L2VPN；
- L2VPN BUM ingress replication；
- C2/FIX 公网静态接入；
- EVPN 路由模型和动态路由 agent；
- 切片热配置（运行时增删 L3/L2 切片，slice agent）；
- Pingmesh 主动探测（端点 agent + 控制器 + 结果采集）。

真实 BGP/EVPN 控制面尚未接入，SID、C 路由和公网路由仍以静态配置为主。

## 分支

```text
feature/parallel-network    41 站点、41 台 BMv2 + 82 台 OVS 当前实现
```

## 快速开始

### 环境要求

- Linux；
- 802.1Q VLAN 支持，必要时执行：

```bash
sudo modprobe 8021q
```

- Mininet 2.3+；
- Open vSwitch（`ovs-vsctl`、`ovs-vswitchd`）；
- p4c（`p4c-bm2-ss`）；
- bmv2（`simple_switch`、`simple_switch_CLI`）。

### 14 站点最小验证（20 切片）

推荐先启动这个子图验证全部功能：它从 41 站点 FITI 拓扑里截取，保留了
**两个真实环 + 枢纽 + 单归叶子**，能覆盖多路径和 TE 绕行；纯链拓扑做不到。

切片成员采用贴近现实的**稀疏分布**（不是每个切片占满所有站点）：20 个切片
共 71 个站点挂接，平均每切片 3.55 站（2–9 站），热点站点 `bj` 承载 11 个切片、
`sh` 承载 10 个，叶子和边缘站点只承载 2–4 个。每个站点只安装自己参与的切片
表项、端点和策略路由；underlay /48 路由由基础控制面全局安装，与切片成员无关。
需要全站点全切片的最坏情况压力配置时，使用 `configs/parallel-min-full.json`。

```bash
make parallel-stop
make parallel-run-min
```

规模：

```text
14 个站点：北京、上海、西安、南京、武汉、成都、北大、
          天津、合肥、重庆、济南、郑州、南昌、银川
20 个切片（10 个 L3VPN + 10 个 L2VPN），VLAN 2-21（VLAN = 切片 ID + 1）
14 台 BMv2（每站点 E）
28 台 OVS（每站点 S1/S2）
114 个 Linux netns（58 个基础节点 + 56 个独立 VM netns；42 台交换机）
```

这 14 个站点在 FITI 实际拓扑中组成两个环：

```text
环①（西环）  bj - xa - cd - chq - wh - zhz - bj
环②（东环）  bj - tjn - jnn - sh - nj - hef - wh - zhz - bj
单归叶子     pku(bj)  ych(xa)  nch(wh)
```

`bj - tjn - jnn - sh` 仍是默认最短路径，TE 的 waypoint 选在环上的
郑州 `zhz`，因此 TE 用例能真正证明“绕开默认路径”。

对应命令：

```bash
make parallel-dump-min
make parallel-evpn-dump-min
```

### 41 站点全量启动

```bash
make parallel-stop
make parallel-run
```

规模：

```text
41 个站点
41 台 BMv2（每站点 E）
82 台 OVS（每站点 S1/S2）
330 个 Linux netns（166 个基础 netns + 164 个独立 VM netns）
82 个宿主机 bridge；tap veth / VXLAN 数量取决于切片成员数（稀疏 4 切片共
25 个成员站点 × 2 主机 × 2 端点 = 100 个 tap veth，50 个 VXLAN 设备）
```

Thrift 端口段被占用时会自动向后寻找空闲端口段，也可以显式指定起始端口：

```bash
sudo python3 parallel_net.py --thrift-base 15000
```

### 停止

```bash
make parallel-stop
```

注意：`parallel-stop` 里的 `mn -c` 会删除本机**所有** OVS bridge。
如果这台机器上还跑着别的 OVS 实验，请先确认再执行。

不要同时运行：

```text
make parallel-run
make parallel-run-min
```

## 拓扑和站点

每个站点：

```text
 / E -- S1 \ 
C         cloud × 2
 \ A -- S2 / 
```

- `E`：BMv2/P4，负责 VRF、L3VPN、L2VPN、SRv6 和 BUM 复制；
- `S1`：OVS，上行放行并行 VLAN；
- `S2`：OVS，上行拒绝并行 VLAN；
- `C`、`A`：Linux netns；
- `cloud`：每站点两台（`cl_<站点>_1`、`cl_<站点>_2`），每台一个宿主机 bridge、两个 VM 端点；
- `pub_border`、`fix`：北京公网边界。

站点之间的核心链路直接使用 FITI 实际拓扑：

```text
configs/fiti.json
41 个节点，43 条链路
```

每个并行网络站点对应一个 FITI 节点，站点 C 路由器按照 FITI 的实际链路
互联，C 路由按 FITI 图的最短路径计算下一跳。

例如北京到上海在最小验证拓扑中经过天津和济南。

## 云主机与宿主机 VXLAN

每站点两台云服务器（PM），两台都在同一台物理机上。每台 PM 内部用
一个开启 VLAN 过滤的 Linux bridge 顶替物理机里的 OVS：每个虚机一条
veth（VM 侧持地址/MAC，bridge 侧是 access 口），每个网络一个 VXLAN
设备，隧道对端是本站点的另一台 PM——两个 VTEP 都在本机，报文在
veth 上转一圈，不产生站外流量。

```text
cl_bj_1（PM-A，带业务上联）                cl_bj_2（PM-B，只有主机 overlay）
├── eth0 -> S1 trunk                       ├── eth1 -> cl_bj_1-eth1（host underlay）
├── eth1 -> cl_bj_2-eth1（underlay）        ├── br_bj_2
├── br_bj_1                                 │   ├── tp_bj_2_1_1 -> ep_bj_2_1_1  ::20
│   ├── tp_bj_1_1_1 -> ep_bj_1_1_1  ::10    │   └── vx_bj_2_1  (VNI 1)
│   ├── tp_bj_1_2_1 -> ep_bj_1_2_1  ::11    │
│   ├── vx_bj_1_1  (VNI 1)                  │
│   └── eth0        (trunk，VLAN 2-5)  │
└── ...
```

```text
VM 侧（ep_*）      : 业务地址 + 独立策略路由表，MTU 1400
access 口（tp_*）  : bridge 口，pvid = 业务 VLAN，untagged
宿主机桥（br_*）   : vlan_filtering=1，静态 FDB 固定本机与对端 VM 的 MAC
VXLAN（vx_*）      : VNI = 网络 ID，local/remote = fd00:0:{站点}:9::1/::2
上联               : PM-A 的 eth0 直接进桥，由桥按 VID 打 tag（单层 802.1Q）
```

转发路径：

| 流量 | 路径 | 线上报文 |
| --- | --- | --- |
| 同站点 VM → VM（跨 PM） | tap → bridge → VXLAN → 对端 bridge → tap | VXLAN（VNI = 网络 ID） |
| 同 PM 的两个 VM | tap → bridge → tap | 普通以太网，不出桥 |
| VM → 其它站点 | tap → bridge → VLAN → S1 → E → SRv6 | 段内 VLAN，跨站点 SRv6 |
| 其它站点 → VM | E → S1 → VLAN → bridge → tap | 同上 |

只有 PM-A 有业务 VLAN 上联，PM-B 的站外流量先经 VXLAN 到 PM-A 再出站点；
这样同站点流量一定走隧道，也不会在 S1 上出现重复帧。

地址和 MAC：

```text
L3：站点 /64 内，主机 h 端点 e -> ::{0x10 + (h-1)*0x10 + (e-1)}
L2：扁平 /64 内，::{0x100 + ((站点-1)*主机数 + (主机-1))*端点数 + (端点-1)}
MAC：02:{站点}:{网络高}{网络低}:{主机}:{端点}
underlay：fd00:0:{站点}:9::1（PM-A）/ ::2（PM-B）
```

- 每个端点有独立的策略路由表和源地址规则，报文按源地址选表；
- 端点地址是 `/64` 加 `noprefixroute`，前缀路由放在各自的策略路由表里；
- 出站点为 VLAN → SRv6；L2VPN 隧道内层不带业务 VLAN，对端 E 解封装后
  按自己的 VSI 重新打上（与真实 `dot1q` 子接口一致）；
- VLAN 子接口不再存在，上联是桥的 trunk 口，避免“桥 + 子接口”各打一次 tag；
- VXLAN 外层 IPv6 继承内层 DSCP（`tos inherit`），与 SRv6 段一致；
- 桥、tap、VXLAN 口都关闭 IPv6，避免 RS/MLD 噪声被当成 BUM 复制进隧道；
- underlay veth 关闭 tx 校验和卸载，抓包看到的 UDP 校验和是真实值。

## 接入交换机（OVS）

- `S1` 上行放行并行 VLAN 2-4094；
- `S2` 上行拒绝并行 VLAN 2-4094，仅保留 VLAN 1；
- VLAN 转发、MAC 学习、广播泛洪由 OVS 完成；
- 接入交换机不再下发静态 `l2_fib`，也不再创建 multicast group；
- 只有 `E` 运行 P4 并占用 Thrift 端口。

查看：

```bash
sudo ovs-vsctl show
sudo ovs-vsctl get port S2_bj-eth1 trunks
sudo ovs-appctl fdb/show S1_bj
```

`S2` 的过滤是 OVS 端口级 VLAN 过滤，入向和出向都会生效。

## 并行网络配置

`configs/parallel.json` 包含 41 站点和 4 个并行网络：

```text
网络 1：L3VPN VLAN 2
网络 2：L3VPN VLAN 3
网络 3：L2VPN VLAN 4
网络 4：L2VPN VLAN 5
```

地址规划：

```text
业务 IPv6 = 240a:a806:{网络 ID}:{站点 ID}::/64
互联 IPv6 = 240a:a806:{网络 ID}:{100 + 站点 ID}::/64
```

每个网络可以用 `sites` 指定成员站点。`configs/parallel.json` 采用稀疏成员：
4 个切片共 25 个站点挂接（13+4+5+3），没有切片占满全部 41 站点。
需要全站点全切片的压力配置时，使用 `configs/parallel-full.json`。

其他可选字段：

```json
"hosts_per_site": 2,
"endpoints_per_host": 2,
"endpoint_mtu": 1400,
"vm_netns": true,
"te_paths": [
    {"network": 1, "src": "bj", "dst": "sh", "via": "zhz"},
    {"network": 2, "src": "bj", "dst": "sh", "via": "chq"},
    {"network": 25, "src": "bj", "dst": "sh", "via": "pku"}
]
```

`vm_netns` 默认 `true`：每台云主机/PM 仍是 `cl_<site>_<host>` netns（承载
bridge/VXLAN/上联），每个 VM 槽位有独立 netns `vm_<site>_<host>_<endpoint>`，
持有该 VM 在所有切片上的端点接口、地址、策略路由和规则；Pingmesh agent 也运行
在 VM netns 内。设为 `false` 可回到“端点 veth 直接放在云主机 netns 内”的旧模式。

`te_paths` 是 SRv6 TE 路径：入口站点用两段 SRH（目的 SID + waypoint SID），
waypoint 站点的 E 做 `End`（`segmentsLeft--`、改写 DA）后再转发出去。
只支持 L3VPN、只支持一个 waypoint。

- `src`/`dst` 必须是切片成员；`via` 可以是任意已知站点，包括**不承载该切片的
  纯中转站点**（上例切片 2 的 `chq`、切片 25 的 `pku` 都不是成员）；
- 切片尚未启动时也可以预先登记 `te_paths`（上例 network 25），热加切片时自动
  安装源端 `srv6_encap_te` 和 waypoint 的 `transit_sid`/`sid_fib`，热删时清理；
- 同一个 waypoint 被多个 TE 切片共享时，`sid_fib` 只安装一次并做引用清理；
- 非成员 waypoint 所在站点的 C 路由器同样会安装到本地 E 的 SID 邻居。

`configs/parallel-min.json` 是 14 站点、20 切片的稀疏验证子集：切片 1 覆盖
bj/sh/tjn/jnn/zhz，切片 3 覆盖 bj/sh/tjn，切片 18 为只在 pku/ych 的叶子 VPN。
20 个切片共 71 个成员站点，切片规模从 2 站到 9 站不等；`configs/parallel-min-full.json` 保留原来的 14 站 × 20 切片全成员
压力配置。切片 1 的 `bj → sh` 默认路径仍经过 `tjn/jnn`，TE waypoint 仍是
绕行的 `zhz`。

稀疏切片有一个容易踩的坑：`bj → sh` 等路径会经过**非该切片成员**的中转站点，
因此 SRv6 underlay locator 路由必须在所有 C 路由器上全局安装；若按切片成员
安装，中转 C 会因缺少远端 /48 路由而丢包。

## EVPN 路由模型

`parallel/evpn.py` 生成：

- EVPN IP Prefix 路由；
- EVPN MAC/IP 路由；
- EVPN Inclusive Multicast 路由；
- RD/RT、VNI、SRv6 SID。

输出：

```bash
make parallel-evpn-dump
```

41 站点稀疏配置结果（切片成员 13+4+5+3）：

```text
17 条 L3 IP Prefix
8 条 L2 IMET
共 25 条本地路由
```

14 站点稀疏配置：36 条 L3 IP Prefix、35 条 L2 IMET，共 71 条本地路由。
Mininet 启动后每个 L2 端点一条 MAC/IP 路由：41 站点配置的 8 个 L2 成员站点 ×
2 主机 × 2 端点 = 32 条，共 57 条；14 站点配置的 35 个 L2 成员站点 × 4 = 140 条，
共 211 条。

## 动态路由 agent

`make parallel-run` 启动后会自动启动 agent：

```text
/tmp/parallel_evpn.sock
```

从项目目录执行：

```bash
cd ~/workspace/FITI_Mininet
python3 parallel_evpn_ctl.py status
python3 parallel_evpn_ctl.py dump
```

动态增加一条 L3 路由：

```bash
cat >/tmp/evpn-route.json <<'JSON'
{
  "type": "ip-prefix",
  "rd": "9425:1",
  "rt": ["9425:1"],
  "prefix": "240a:a806:1:5:abcd::/80",
  "vni": 1,
  "sid": "fd00:0:5:1::1:1",
  "origin": "xa",
  "next_hop": "fd00:0:5:1::1:1"
}
JSON

python3 parallel_evpn_ctl.py advertise --file /tmp/evpn-route.json
python3 parallel_evpn_ctl.py withdraw --file /tmp/evpn-route.json
```

支持：

- L3 IP Prefix 的 advertise/withdraw；
- L2 MAC/IP 已知单播的 advertise/withdraw；
- 路由校验和 RouteTable 回滚；切片热加/删会同步更新 RouteTable。

IMET/BUM multicast group 仍由静态控制面安装。

## 切片热配置

`make parallel-run` / `make parallel-run-min` 启动时同时启动 slice agent：

```text
/tmp/parallel_slice.sock
```

运行时增删切片（不重启拓扑，已有切片流量不受影响）：

```bash
# 热加一个 L3 切片 21（bj、sh 两站点）；默认仅运行时有效
python3 parallel_slice_ctl.py add --id 21 --vpn l3 --sites bj,sh

# 永久配置：写回 config JSON，重启后仍然生效
python3 parallel_slice_ctl.py add --id 21 --vpn l3 --sites bj,sh --persistent

# 查看当前切片（含 persistent 标记）/ 表容量占用
python3 parallel_slice_ctl.py list
python3 parallel_slice_ctl.py status

# 运行时查看/增删 TE 路径
python3 parallel_slice_ctl.py te-list
python3 parallel_slice_ctl.py te-add --network 1 --src bj --dst tjn --via zhz
python3 parallel_slice_ctl.py te-del --network 1 --src bj --dst tjn --via zhz

# 热删；如果该切片是永久配置，同时从 config JSON 移除
python3 parallel_slice_ctl.py del --id 21
```

实现：`parallel/hotplug.py`（增删逻辑 + 校验 + 回滚）、
`parallel/slice_agent.py`（Unix socket）、`parallel_slice_ctl.py`（客户端）。

- 支持 L3/L2 切片（L2 含 multicast group / `l2_bum` / `l2_rep_sid`）；
- L3 切片自动按 `te_paths` 下发 `srv6_encap_te`、waypoint 的
  `transit_sid`/`sid_fib`（支持非成员 waypoint，删除时清理）；
- add/del 同步更新 `net.evpn_routes`（EVPN RouteTable），动态路由 agent 可见；
- 校验 ID 1-4093、重复 ID、站点合法、TE 路径端点/类型、P4 表容量；
- 支持运行时增删 TE 路径（自动更新源 E 的 `srv6_encap_te`、waypoint `transit_sid`/`sid_fib`）；
- add 中途失败会逆序回滚（含 TE 表项、C 邻居、EVPN 路由）；
- 热加默认不修改 config JSON；加 `--persistent`
  （或 JSON 请求 `"persistent": true`）会把切片写回 `config JSON` 的
  `networks`（原子替换文件），删除永久切片会同步从配置移除；
  `list` 返回每个切片的 `persistent` 标记，`status` 返回永久/临时数量；
- 运行时临时切片和 TE 路径变化记录在 `runs/parallel_state.json`
  （`parallel_net.py --state-file` 可改，`--no-state` 关闭），进程重启后自动恢复；
- slice agent、EVPN agent 与 Pingmesh 共用控制锁，探测轮次不会观察到
  半删除切片；`SIGTERM`/`SIGINT` 会优雅停止服务并清理拓扑；
- 新端点地址要等 DAD（约 2 秒）才能发流量。

端到端验证（需要 root）：

```bash
sudo python3 tools/hotplug_min.py
```

## Pingmesh 主动探测

探针由切片成员站点上的云主机端点 agent 发出：每个 `cl_<site>_<host>`
netns 内启动一个轻量 agent，控制器通过 Unix socket 下发探测任务；agent 用
`ping6 -I <切片源地址>` 绑定切片端点源地址，报文会经过该切片的策略路由、
VLAN、E 的 VRF/VSI 和 SRv6/L2 隧道到达同切片远端端点。

### 独立运行一轮

```bash
# 14 站点 20 切片全部探测（site 模式：每站点一个代表端点）
make pingmesh-min

# 只探测切片 1,2,3；输出到指定目录
sudo python3 tools/pingmesh.py --config configs/parallel-min.json \
    --slices 1,2,3 --rounds 1 --out runs/pingmesh/demo
```

输出：

```text
runs/pingmesh/<时间戳>/probes.jsonl   # 每条探测明细
runs/pingmesh/<时间戳>/summary.json   # 整体与按切片汇总
```

`--scope site`（默认）每个成员站点选 host1/endpoint1 一个代表端点；
`--scope endpoint` 使用主机/端点的全部组合，并跳过同一云主机内部的探测对。
默认双向探测，`--one-way` 只测一个方向。

### 分段遥测验证

`tools/validate_segmented.py` 在 14 站点 min 拓扑上，用接口抓包时间戳把一个往返
探测拆成接入段、PE ingress→egress 段、核心 C 段、waypoint 段和目的接入段，
验证组合 RTT、`tc netem` 注入归因、100% 丢包定位、TE 路径变更后的缓存失效，
以及“每对都探测”与“段复用补测”的探测数量差异：

```bash
make validate-segmented
```

结果写入 `runs/segmented-validation/report.json`。

### 在运行中的拓扑里使用控制服务

`make parallel-run` / `make parallel-run-min` 启动时会启动 Pingmesh 服务：

```text
/tmp/parallel_pingmesh.sock
```

```bash
python3 parallel_pingmesh_ctl.py status
python3 parallel_pingmesh_ctl.py endpoints --slices 1,2
python3 parallel_pingmesh_ctl.py run --slices 1,2,3 --count 3
python3 parallel_pingmesh_ctl.py run --slices 1 --scope endpoint
python3 parallel_pingmesh_ctl.py start --slices 1 --interval-seconds 5 --rounds 0
python3 parallel_pingmesh_ctl.py stop
python3 parallel_pingmesh_ctl.py results --limit 20
```

`results` 返回最近记录和整体/按切片汇总；汇总包含探测数、成功数、平均丢包率、
平均 RTT 和最大 RTT。Pingmesh agent 只在需要探测的云主机上按需启动，退出
拓扑时随服务一起停止。

实现：`parallel/pingmesh.py`（端点发现/探测对生成/控制器/服务）、
`parallel/pingmesh_agent.py`（云主机 netns 内探针 agent）、
`parallel_pingmesh_ctl.py`（客户端）、`tools/pingmesh.py`（独立实验脚本）。

## 验证示例

### L3VPN（14 站点最小验证）

按源地址绑定（`-I <源地址>`），不要用 `v2` 这类网卡名：
VLAN 子接口上没有地址，按网卡绑会直接 bind 失败。

```text
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:2::10
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:2::11
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:14::10
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:23::10
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:1::11
```

### L3VPN（41 站点全量）

```text
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:3::10
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:5::10
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:41::10
```

### L2VPN

```text
cl_bj_1 ping6 -c 3 -I 240a:a806:3:1::100 240a:a806:3:1::101
cl_bj_1 ping6 -c 3 -I 240a:a806:3:1::100 240a:a806:3:1::102
cl_bj_1 ping6 -c 3 -I 240a:a806:3:1::100 240a:a806:3:1::104
```

### BUM

链路本地组播必须绑网卡，不能绑源地址：

```text
cl_bj_1 ping6 -c 3 -I ep_bj_1_1_3 ff02::1
```

### 公网

```text
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 2001:255:0:100::2000
```

### SRv6 TE（经 waypoint）

```text
# 配置里 te_paths 指定 bj -> sh 经 zhz；在郑州 C 上抓 SRv6 外层
C_zhz tcpdump -i any -nn 'ip6 and proto 43'
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:2::10
```

进 waypoint 时 `segleft=1`、DA 是郑州 SID；出 waypoint 时 `segleft=0`、DA 改成上海 SID。

### 同站点 VXLAN

```text
# cl_bj_1 上抓 VXLAN，同时在 cl_bj_1 里 ping cl_bj_2 的端点
cl_bj_1 tcpdump -i any -nn 'udp port 4789'
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:1:1::20
cl_bj_1 bridge fdb show | grep 02:01:00:01:02:01
```

### 业务流量（TCP / HTTP）

```text
# 北京起服务端，上海作为客户端
cl_bj_1 iperf -s -V -B 240a:a806:1:1::10 -p 5201
cl_sh_1 iperf -c 240a:a806:1:1::10 -V -B 240a:a806:1:2::10 -p 5201 -t 3

cl_bj_1 sh -c 'cd /tmp/httpd && python3 -m http.server 8081 -b 240a:a806:1:1::10'
cl_sh_1 curl -6 -o /dev/null http://[240a:a806:1:1::10]:8081/f.bin
```

### 跨网络隔离（负向测试）

用最小验证拓扑里的上海站点：

```text
# 网络 2 内部：应成功
cl_bj_1 ping6 -c 3 -I 240a:a806:2:1::10 240a:a806:2:2::10

# 从网络 1 访问网络 2：应 100% 丢包
cl_bj_1 ping6 -c 3 -I 240a:a806:1:1::10 240a:a806:2:2::10
```

隔离由两处共同保证：

- 云主机按源地址选择 `20000+网络 ID` 的策略路由表，不会把流量切到别的切片；
- E 按 VLAN 映射到不同 VRF，VRF 1 里没有网络 2 的业务前缀，直接丢弃。

## 常用命令

```bash
make parallel-p4              # 编译 P4
make parallel-dump            # 41 站点拓扑
make parallel-dump-min        # 14 站点拓扑
make parallel-evpn-dump       # 41 站点路由模型
make parallel-evpn-dump-min   # 14 站点路由模型
make test-evpn                # EVPN 路由模型测试
make test-hotplug             # 切片热配置校验测试
make test-pingmesh            # Pingmesh 端点发现/解析测试
make test-ovs                 # OVS 接入交换机配置测试
make test-verify              # 验收用例和配置渲染测试
make test                     # 全部单元测试

make verify-dry               # 免 root，校验用例和配置
make verify-min               # 14 站点 × 20 切片功能验收
make verify-full              # 41 站点功能验收
make render-config            # 重新生成真实设备配置基线

make parallel-run             # 41 站点，41 台 BMv2 + 82 台 OVS
make parallel-run-min         # 14 站点，14 台 BMv2 + 28 台 OVS
make parallel-run-no-cli      # 41 站点后台模式
make parallel-stop            # 清理
```

## 功能验收

接入真实平台前的功能验证，判定 pass / fail，不做性能测量：

```bash
make parallel-stop
make verify-dry
make verify-min      # 14 站点 × 20 切片（稀疏成员），46 条用例
make verify-full     # 41 站点
```

覆盖：

- 同网络互通、跨网络隔离；
- S1 放行、S2 拒绝并行 VLAN；
- P4 表项（`local_sid`、`l3_fib`、`l2_tunnel`）；
- 云主机策略路由和 C 路由器 underlay 路由；
- EVPN agent 动态增删路由；
- 运行时热加/删切片（L3/L2 + BUM，`--tag hotplug`）；
- 链路 down/up（默认跳过，`--tag faults`）。

运行时会逐条显示 `PASS`/`FAIL`/`SKIP`、spinner 和 ETA；非 TTY 环境自动关闭动画。
报告写到 `runs/<时间戳>/`，失败用例会附带表项和路由 dump。
详见 [docs/VERIFICATION.md](docs/VERIFICATION.md)。

### 路径映射

从同一份配置生成 overlay 业务路径和 underlay 物理路径对照表：

```bash
python3 tools/path_map.py --config configs/parallel-min.json \
    --network 1 --src bj_1 --dst sh_1

# 同站点两台主机
python3 tools/path_map.py --config configs/parallel-min.json \
    --network 1 --src bj_1 --same-site

# 所有网络
python3 tools/path_map.py --config configs/parallel-min.json \
    --network all --src bj_1 --dst sh_1
```

输出逐段列出物理设备、封装（VLAN / SRv6 L3 / SRv6 L2 / IPv6 外层）
和说明。同站点显示 S1 二层转发，跨站点显示 VLAN → SRv6 → VLAN。
基线文件：`configs/expected/path-map-min.md`。

配置同源：仿真表项和真实设备 CLI 都由 `configs/parallel*.json` 生成。

```bash
python3 tools/render_config.py --config configs/parallel-min.json --target huawei
python3 tools/render_config.py --config configs/parallel-min.json --target sim
python3 tools/render_config.py --config configs/parallel-min.json --target ovs
```

## 目录结构

```text
fiti/                       共享 Mininet/P4 辅助
├── log.py                  日志
├── p4_mininet.py           P4Host / P4Switch
└── paths.py                项目路径

parallel/                   并行网络实现
├── bmv2.py                 Thrift CLI 辅助
├── config.py               站点、网络、VLAN、IPv6
├── topology.py             C/E/A/S1/S2/cloud（E 为 BMv2，S1/S2 为 OVS）
├── switch.py               BMv2 交换机封装
├── ovs.py                  S1/S2 的 OVS VLAN 配置
├── evpn.py                 EVPN 路由模型
├── evpn_agent.py           动态路由 agent
├── pingmesh.py             Pingmesh 控制器 + 服务
├── pingmesh_agent.py       云主机端点探针 agent
├── hotplug.py              切片热配置（增删 + 校验 + 回滚）
├── slice_agent.py          切片热配置 agent
├── control.py              E 的静态 P4 表项
├── runtime.py              Mininet 构建
└── p4.py                   P4 编译和名称解析

configs/
├── fiti.json               FITI 实际拓扑数据（41 节点/43 链路）
├── parallel.json           41 站点稀疏切片配置
├── parallel-min.json       14 站点 × 20 切片稀疏验证配置
├── parallel-full.json      41 站点全成员压力配置（4 切片）
├── parallel-min-full.json  14 站点 × 20 切片全成员压力配置
├── parallel-4000-temp.json 41 站点 × 4000 切片（2 主机 × 2 端点，测试用）
├── parallel-4000-lite-temp.json 41 站点 × 4000 切片（均衡、1 主机 × 1 端点）
└── expected/
    └── huawei-min.txt      真实设备配置基线（golden）

verify/                     功能验收
├── runner.py               用例执行器
├── spec.py                 用例加载与校验
├── report.py               报告与 JUnit
└── cases/                  验收用例

tools/
├── render_config.py        仿真/设备/OVS 配置渲染
└── path_map.py             overlay/underlay 路径映射

docs/
├── PARALLEL_NETWORK_DESIGN.md
├── VERIFICATION.md
└── REQUIREMENTS.md         需求文档（并行网络 + UNIT bitmap 合并）

p4src/parallel_vpn.p4       VLAN + L3/L2VPN + SRv6 + BUM
parallel_net.py             并行网络 CLI
parallel_evpn.py            EVPN 路由模型 CLI
parallel_evpn_ctl.py        agent 客户端
parallel_slice_ctl.py       切片热配置客户端
parallel_pingmesh_ctl.py    Pingmesh 控制客户端
```

## 已知限制

- 当前是 4 个静态网络，不是 需求文档的 400 个网络；
- 默认配置采用稀疏成员（贴近现实）；全站点全切片的压力配置见 `*-full.json`；
- SID、C 路由和公网路由仍是静态配置；
- 没有真实 BGP/EVPN 会话、Route Reflector 或 EVPN NLRI 编解码；
- L2 BUM multicast group 是静态生成的；
- VXLAN 回退模式只支持已知单播；
- SRv6 TE 路径来自静态配置（`te_paths`），只支持 L3VPN 和单个 waypoint；waypoint 可为非切片成员，热加/删切片会同步安装/清理 TE 表项；
- 动态 agent 只支持 L3 IP Prefix 和 L2 MAC/IP 已知单播；
- 接入交换机是 OVS，L2 转发靠 MAC 学习，不是 EVPN 下发的静态 FIB；
- 41 台 BMv2 仍然占用较多资源，全量启动较慢；
- 每站点 2 主机 × 2 端点固定产生 166 个 netns、82 个 bridge；tap veth / VXLAN
  随切片成员数增长（当前 41 站点稀疏配置为 100 tap / 50 VXLAN，全成员配置为
  328 / 328）；资源占用见 VERIFICATION.md；
- 同站点跨 PM 的流量走 VXLAN（VNI = 网络 ID），两个 VTEP 都在本机；
- L2 远端主机之间依赖 ND 解析，不再逐主机下发静态邻居；
- SRv6 封装有额外开销（L3 64B、L2 78B），端点 MTU 默认 1400（`endpoint_mtu`），
  超过端点 MTU 的报文在主机侧就被拒绝，不会被隧道黑洞；

## 故障排查

### 端口占用

```bash
make parallel-stop
sleep 10
```

不要在全量实例仍在运行时重复执行启动命令。

检查实际端口：

```bash
sudo ss -tanp | grep ':端口号'
sudo lsof -nP -iTCP:端口号
```

### 启动报 `File exists`

原因是上一次实例没有完全清理，留下了 `A_bj-eth1`、`S2_bj-eth1` 一类接口：

```text
Error creating interface pair (A_bj-eth1,S2_bj-eth1): RTNETLINK answers: File exists
```

现在的处理：

- `make parallel-run*` 启动前会自动删除残留接口；
- 如果检测到另一份 `parallel_net.py` 还在运行，会直接拒绝并打印 PID；
- `make parallel-stop` 会先等 CLI 正常退出（最多 20 秒），再升级到 KILL。

手动检查：

```bash
sudo python3 -m parallel.cleanup --dry-run   # 只列出残留接口
sudo python3 -m parallel.cleanup             # 删除
```

### `Network is unreachable`

```text
cl_bj_1 ip -6 addr show ep_bj_1_1_1
cl_bj_1 ip -6 rule show
cl_bj_1 ip -6 route show table 20016
cl_bj_1 ip -6 route get 240a:a806:1:2::10 from 240a:a806:1:1::10
```

按源地址查表，所以 `route get` 和 `ping` 都要带 `from` / `-I <源地址>`；
只写 `ip -6 route get <目的>` 会走主表，看不到端点自己的表。

### `ip link add ... type vxlan` 报 `Unknown device type`

内核模块没有加载。非初始 namespace 里的设备创建不会触发模块自动加载，
所以启动脚本会先 `modprobe`。手动确认：

```bash
sudo modprobe vxlan
lsmod | grep vxlan
```

### 上联出现双层 VLAN（QinQ）

说明桥的 trunk 口又套了一层 VLAN 子接口。上联必须是**原设备**（`eth0`）
直接进桥，由桥按 VID 打 tag；桥和子接口各打一次就会出现两层 802.1Q，
E 的 `set_trunk` 会把这种帧丢掉。

### `ping` 报 `bind: Cannot assign requested address`

端点地址还在 IPv6 重复地址检测（tentative）阶段。等 1-2 秒即可；
`verify/runner.py` 会自动等所有端点离开 tentative 再开始跑用例。

### 启动报 `name not a valid ifname`

站点简称太长：Mininet 的接口名是 `<节点名>-ethN`，上限 15 字节。
`cl_<站点>_<序号>-eth0` 超长时会在建 veth 时失败（例如 6 个字母的简称）。
`configs/*.json` 加载时会提前校验并报错，遇到时把站点简称改短。

### agent 连接失败

```bash
cd ~/workspace/FITI_Mininet
python3 parallel_evpn_ctl.py status
```

或：

```bash
python3 /home/mxd/workspace/FITI_Mininet/parallel_evpn_ctl.py status
```

### OVS 异常

如果启动时报：

```text
Error connecting to ovs-db with ovs-vsctl
```

说明 `ovs-vswitchd` / `ovsdb-server` 没运行：

```bash
pgrep -af ovs-vswitchd
sudo systemctl restart openvswitch-switch
sudo ovs-vsctl show
```

查看接入交换机的 VLAN 和 MAC 表：

```bash
sudo ovs-vsctl get port S2_bj-eth1 trunks
sudo ovs-appctl fdb/show S1_bj
```

### 并行 VLAN 从 S2 泄漏

确认 S2 上行的 trunk 列表里只有 VLAN 1，没有并行 VLAN 2-4094：

```bash
sudo ovs-vsctl get port S2_bj-eth1 trunks
```

残留配置会随 `make parallel-stop` 里的 `mn -c` 清除。

### VLAN 子接口不存在

```bash
sudo modprobe 8021q
make parallel-stop
make parallel-run-min
```
