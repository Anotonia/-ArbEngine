# ArbEngine v0.3.1-rc.1 独立验收

日期为 2026 年 12 月 1 日，Europe/Madrid。实现提交为 `6fd60f05a40dce6149c5e4159b632c393893a29c`。发行候选标签包含本份证据。

## 验收结论

| 验收项 | 结论 | 证据 |
| --- | --- | --- |
| GCC 14.2 C++20 Release | 通过。构建启用 `-O3 -DNDEBUG -Werror` | [编译记录](build-release.txt) |
| 独立运行验证 | 通过。14 组核心测试、12 项 RPC 与回放测试、8 项演化测试。10,006 组 Python 任意精度报价对照和 10,000 组费用公式对照通过 | [测试记录](tests-release.txt) |
| ASan 和 UBSan | 通过上述测试。当前沙箱下关闭 LeakSanitizer | [Sanitizer 记录](tests-gcc-sanitizers.txt) |
| 影子闭环 | 20 个连续合成区块，21 次轮询，10 个模型候选，逐块决策与回放一致 | [运行摘要](fixture/fixture-run.json) · [逐块决策](fixture/fixture-shadow.jsonl) · [逐块回放](fixture/fixture-replay.jsonl) |
| RPC 白名单 | 162 次只读调用，分别为 1 次 `eth_chainId`、41 次 `eth_getBlockByNumber`、120 次 `eth_call` | [RPC 记录](fixture/fixture-rpc-requests.jsonl) |
| 策略筛选 | 13 套候选在前 13 个区块训练。单个训练冠军在剩余 7 个区块出 3 次模拟信号，两次报告逐字节一致 | [策略演化结果](fixture/fixture-evolution.json) |
| 真实市场采集 | 阻塞。6 个公共端点均连接超时，0 个主网快照获准进入归档 | [端点探测记录](public-rpc-probes.jsonl) |
| 远程 CI | 配置具备 GCC Release 和 Clang ASan/UBSan 两条路径。当前远端未接通，CMake/CTest 未在本地环境执行 | [CI 定义](../../.github/workflows/ci.yml) |
| EVM 与收益 | EVM 执行、成交及到账验收未完成。所有运行 `execution_enabled=false`，真实损益字段为空 | [运行摘要](fixture/fixture-run.json) |

## 性能

每个跳数组合 3 次运行，每次 10,000 个单池更新。每列取三个运行各自统计值的中位数。共享机器，未固定核心。基准计量范围为本地增量路径，不含 RPC、序列化或 EVM。

| 搜索上限 | 资金池 | 路径 | P50 | P95 | P99 | 每秒事件 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 跳 | 299 | 992 | 1.274 µs | 1.368 µs | 2.019 µs | 649,813 |
| 4 跳 | 299 | 1,776 | 2.714 µs | 5.848 µs | 24.699 µs | 241,569 |

20 区块合成回环中，快照采集中位数 1.175 ms，最大值 5.546 ms。影子核心中位数 9.323 µs，回放核心中位数 1.649 µs。实验使用合成出块时间、合成储备以及本地测试服务，公开网络和链上端到端延迟没有纳入。受控溢出检查 A/B 与 arm64 编译器前端检查另附，Apple Silicon 完整构建仍待验证。

[基准环境](benchmark-environment.txt) · [三跳样本](benchmark-3hop.jsonl) · [四跳样本](benchmark-4hop.jsonl) · [溢出检查 A/B](overflow-guards-ab.jsonl) · [arm64 检查](arm64-builtin-check.txt)

## 下一轮主网放行

在可访问的 HTTPS Ethereum RPC 上采集真实连续区块，至少做两家独立来源的区块哈希及池状态对照。独立复跑同一归档，记录信号、失败原因、分位耗时及真实数据的完整度。完成后才能声称通过真实市场影子闭环。真实资金放行所需的 EVM 模拟、实际成本、异常止损与人工授权作为独立门槛。
