# ArbEngine v0.3.2-rc.1 独立验收

日期为 2026 年 12 月 1 日，Europe/Madrid。实现提交为 `746e679420a6c38d3b3ed82aa5dd6db98d8ac438`。发行候选标签包含本份证据。

## 验收结果

| 项目 | 结论 | 证据 |
| --- | --- | --- |
| GCC 14.2 C++20 Release | 干净构建通过，使用 `-O3 -DNDEBUG -Werror` | [编译记录](build-release.txt) |
| 独立集成验收 | 12 项恢复测试全部通过，含原生 WebSocket、超限缺块、断线回退和重连、错误链 ID、重组、暂态错误和无重复回填 | [Release 测试](tests-release.txt) |
| 核心与回归验证 | 14 组核心、12 项旧 RPC 和回放验收、8 项策略演化、10,006 组整数报价及 10,000 组费用公式验证均通过 | [Release 测试](tests-release.txt) |
| ASan 和 UBSan | 同一测试套件通过。当前沙箱下关闭 LeakSanitizer | [Sanitizer 测试](tests-gcc-sanitizers.txt) |
| 归档兼容 | 使用 v0.3.2 回放 v0.3.1 的 20 条 v1 归档，决策字段逐块一致 | [兼容验证](archive-compatibility.txt) |
| 真实主网 | 本轮环境没有配置可达的只读 HTTPS／WSS RPC。真实链采集和延迟验收待完成 | [前轮公共端点证据](../v0.3.1/public-rpc-probes.jsonl) |
| GitHub 与 CI | 本轮在工作区交付。Make 已实际运行，CMake/CTest 和远端 CI 尚待验证 | [构建与 CI](../../Makefile) · [工作流](../../.github/workflows/ci.yml) |

## 20 区块故障注入运行

两段回填恢复 5 个区块，期间注入一次 HTTP 503。客户端重新验证链 ID，重试后继续归档。WebSocket 断开一次，切回 HTTP 后重新订阅。一条宣告其他高度的合成 WebSocket 通知只触发了 HTTP 查询，归档采用 HTTP 校验后的区块。20 个区块全部连续、去重并与回放决策一致，10 个区块产生合成模型候选。重复试验的事件、回填、候选、调用与采集路径计数一致。执行关闭，实际损益为空。

本地回环采集中位数 **0.595 ms**，核心计算中位数 **4.642 µs**，两段验证回填分别 **1.694 ms** 和 **1.256 ms**。单段回填计时包含采集和规范链复核。断流等待和重试退避另外发生。影子整段运行 **530.044 ms**。这些数字来自本地合成环境。

[运行摘要](recovery/summary.json) · [逐块决策](recovery/shadow.jsonl) · [回放](recovery/replay.jsonl) · [HTTP 请求](recovery/http-requests.jsonl) · [WebSocket 订阅](recovery/ws-subscriptions.jsonl) · [演化报告](recovery/evolution.json)

## 核心性能

每个跳数组合 3 次，每次 10,000 个单池更新。每列统计为三个运行各自指标的中位数。共享机器，未固定核心。本地增量路径测量排除网络、序列化和 EVM。

| 搜索上限 | P50 | P95 | P99 | 每秒事件 |
| --- | ---: | ---: | ---: | ---: |
| 3 跳 | 0.651 µs | 0.681 µs | 0.861 µs | 1,380,908 |
| 4 跳 | 1.382 µs | 2.003 µs | 2.053 µs | 594,858 |

[基准环境](benchmark-environment.txt) · [三跳样本](benchmark-3hop.jsonl) · [四跳样本](benchmark-4hop.jsonl)

## 运行边界

回填和重试由参数单独启用。回填范围受缺失高度、数据新鲜度和总期限限制。链分叉、错链及不可验证的状态立即终止，已归档行保留。当前恢复面向进程存活期间的短断流。跨进程恢复、Sync 储备事件流、真实链双节点对账和 EVM 交易验证仍是独立工作项。
