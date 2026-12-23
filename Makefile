P4C      ?= p4c-bm2-ss
PARALLEL_P4_JSON  = build/parallel_vpn.json
PARALLEL_P4INFO   = build/parallel_vpn.p4info.txt

.PHONY: all clean parallel-p4 parallel-dump parallel-evpn-dump \
        parallel-dump-min parallel-evpn-dump-min test test-config test-evpn \
        test-ovs test-control test-cleanup test-verify test-path-map \
        test-hotplug test-pingmesh test-state \
        verify-dry verify-min verify-full verify-isolation verify-faults \
        render-config path-map path-map-golden \
        parallel-run parallel-run-no-cli parallel-run-min \
        parallel-run-no-cli-min parallel-stop fix-tty \
        pingmesh-min validate-segmented

all: parallel-p4

clean:
	rm -rf build pcap
	-sudo pkill -f simple_switch
	-sudo mn -c
	-rm -f /tmp/parallel_evpn.sock /tmp/parallel_slice.sock \
		/tmp/parallel_pingmesh.sock

parallel-p4:
	@mkdir -p build
	$(P4C) --arch v1model --p4runtime-files $(PARALLEL_P4INFO) \
		-o $(PARALLEL_P4_JSON) p4src/parallel_vpn.p4

parallel-dump:
	python3 parallel_net.py --dump

parallel-evpn-dump:
	python3 parallel_evpn.py --dump --validate

# 14 站点 / 20 切片最小验证子集
parallel-dump-min:
	python3 parallel_net.py --config configs/parallel-min.json --dump

parallel-evpn-dump-min:
	python3 parallel_evpn.py --config configs/parallel-min.json --dump --validate

test: test-config test-evpn test-ovs test-control test-cleanup test-verify \
      test-path-map test-hotplug test-pingmesh test-state

test-config:
	python3 -m unittest tests.test_config

test-evpn:
	python3 -m unittest tests.test_evpn

test-ovs:
	python3 -m unittest tests.test_ovs

test-control:
	python3 -m unittest tests.test_control

test-cleanup:
	python3 -m unittest tests.test_cleanup

test-verify:
	python3 -m unittest tests.test_verify

test-path-map:
	python3 -m unittest tests.test_path_map

test-hotplug:
	python3 -m unittest tests.test_hotplug

test-pingmesh:
	python3 -m unittest tests.test_pingmesh

test-state:
	python3 -m unittest tests.test_state

# Pingmesh：在 14 站点 20 切片上跑一轮主动探测
pingmesh-min: parallel-p4
	sudo python3 tools/pingmesh.py --config configs/parallel-min.json \
		--rounds 1

# 分段原子化遥测验证：netem 注入、组合 RTT、丢包定位、TE 变更与探测复用
validate-segmented:
	sudo python3 tools/validate_segmented.py --config configs/parallel-min.json \
		--out runs/segmented-validation

# overlay/underlay 路径映射
path-map:
	python3 tools/path_map.py --config configs/parallel-min.json \
		--network 1 --src bj_1 --dst sh_1

path-map-golden:
	python3 tools/path_map.py --config configs/parallel-min.json \
		--network 1 --src bj_1 --dst sh_1 \
		--out configs/expected/path-map-min.md

# 功能验收：不需要 root，只校验用例与配置
verify-dry:
	python3 verify/runner.py --config configs/parallel-min.json --dry-run

# 功能验收：4 站点最小拓扑
verify-min: parallel-p4
	sudo python3 verify/runner.py --config configs/parallel-min.json

# 功能验收：41 站点全量
verify-full: parallel-p4
	sudo python3 verify/runner.py --config configs/parallel.json

# 只跑隔离或故障用例
verify-isolation:
	sudo python3 verify/runner.py --config configs/parallel-min.json \
		--tag isolation

verify-faults:
	sudo python3 verify/runner.py --config configs/parallel-min.json \
		--tag faults

# 重新生成真实设备配置基线
render-config:
	python3 tools/render_config.py --config configs/parallel-min.json \
		--target huawei --out configs/expected/huawei-min.txt

parallel-run: parallel-p4
	sudo python3 parallel_net.py

parallel-run-no-cli: parallel-p4
	sudo python3 parallel_net.py --no-cli

parallel-run-min: parallel-p4
	sudo python3 parallel_net.py --config configs/parallel-min.json

parallel-run-no-cli-min: parallel-p4
	sudo python3 parallel_net.py --config configs/parallel-min.json --no-cli

# 先恢复终端，避免整个清理过程的输出“阶梯式”错位；
# 然后发 SIGINT 让 Mininet CLI 走 finally（readline 会还原 termios），
# 再升级到 TERM/KILL。pkill 模式用 [p]/[s] 防止匹配到 recipe 自己的 shell。
parallel-stop:
	-stty sane 2>/dev/null || true
	sudo python3 -m parallel.stop

# 在终端不回显时手动执行：make fix-tty
fix-tty:
	-stty sane 2>/dev/null || true
	-printf '\033[?1000l\033[?1002l\033[?1003l\033[?1006l\033[?2004l'
	@echo
	@echo "终端状态已重置；如果仍然异常，执行 reset"
