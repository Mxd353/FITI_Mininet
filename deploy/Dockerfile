# FITI 并行网络仿真：运行环境镜像
#
# 构建：docker build -t fiti-p4:2026-11 deploy/
# 说明：镜像只负责"软件版本可复现"；sysctl/内核模块/ulimit 由 setup-host.sh 处理。

FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
SHELL ["/bin/bash", "-c"]

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl gnupg \
        git make cmake g++ bison flex libtool pkg-config \
        python3 python3-pip python3-setuptools python3-yaml sudo \
        iproute2 iputils-ping tcpdump tcpreplay ethtool tmux less vim procps psmisc \
        mininet openvswitch-switch \
        libboost-all-dev libgmp-dev libjudy-dev libreadline-dev libnanomsg-dev \
        libssl-dev protobuf-compiler libprotobuf-dev libpcap-dev libelf-dev \
    && rm -rf /var/lib/apt/lists/*

# p4c + bmv2（Ubuntu 22.04 的 p4lang 官方 OBS 源）
RUN echo "deb http://download.opensuse.org/repositories/home:/p4lang/xUbuntu_22.04/ /" \
        > /etc/apt/sources.list.d/p4lang.list \
    && curl -fsSL "https://download.opensuse.org/repositories/home:/p4lang/xUbuntu_22.04/Release.key" \
        | gpg --dearmor -o /etc/apt/trusted.gpg.d/p4lang.gpg \
    && apt-get update && apt-get install -y --no-install-recommends p4lang-p4c p4lang-bmv2 p4lang-pi \
    && rm -rf /var/lib/apt/lists/*

# 构建期自检：缺工具就直接失败，不要等运行到一半才发现
RUN for c in p4c-bm2-ss simple_switch simple_switch_CLI ovs-vsctl mn python3; do \
        command -v "$c" >/dev/null || { echo "缺少 $c"; exit 1; }; \
    done

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

WORKDIR /work
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]
