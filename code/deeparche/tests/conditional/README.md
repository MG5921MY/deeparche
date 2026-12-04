# Conditional benchmarks（L2/L3）

> 本目录**不进入 L1 自动发现**（`run_all_tests.py` 只 glob `tests/test_*.py`，
> 非递归）。以下命令均为显式运行，工作目录 = 仓库根。

## L2（常规发版）

```powershell
# 200 轮缓存守卫（L1 环境变量开启；本目录脚本提供 3000 轮 soak）
# 注意：RSS 预算（默认 240MB）是 3000 轮 L3 口径；200 轮只判 prefix_breaks，
#       故显式放宽 RSS（RSS 结论以 L3 为准）。
python code/deeparche/tests/conditional/stress_300.py --turns 200 `
  --progress-every 200 --max-rss-mb 4096 `
  --report .tmp/release_smoke/guard_200.json

# 10k 冷启动投影（median < 50ms；p95 < 80ms）
python code/deeparche/tests/conditional/projection_bench_10k.py `
  --events 10000 --runs 5 `
  --json .tmp/release_smoke/projection_bench_10k.json
```

## L3（大架构变动）

```powershell
# 3000 轮 soak（prefix_breaks 必须 0；RSS 无泄漏趋势）
python code/deeparche/tests/conditional/stress_300.py --turns 3000 `
  --progress-every 500 --report .tmp/soak_test/soak_test_report.json

# 3000 轮毒化 recovery 压测（发布审计项）
python code/deeparche/tests/conditional/recovery_bench_3000.py
```

## 边界

- 本目录脚本只读运行（会话/配置均为 mock；报告写 `.tmp/`）；
- 不进入正式 wheel（`tests/` 由发行声明排除）；
- L1 的 50/200 轮由 `tests/test_context_cache_p0.py` 调度同一 `stress_300.py`。
