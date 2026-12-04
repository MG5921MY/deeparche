"""性能冒烟（B2 2026-09-12——底座关键路径数值基线）。

阈值宽松（约 10× 余量）——目的只抓**灾难性回退**，不做精确基准。
基线数据见 scripts/benchmark.py（同源函数）。
"""

import importlib.util
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


def _load_bench():
    path = code_dir / "deeparche" / "scripts" / "benchmark.py"
    spec = importlib.util.spec_from_file_location("dach_benchmark", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_perf_smoke():
    """四条关键路径均在宽松阈值内（灾难性回退即失败）。"""
    b = _load_bench()
    checks = [
        ("context_build", b.bench_context_build(turns=200, iters=50), 50.0),
        ("tool_lookup", b.bench_tool_lookup(tools=50, iters=1000), 2.0),
        ("resume_rebuild", b.bench_resume_rebuild(messages=200, iters=10), 500.0),
        ("session_roundtrip", b.bench_session_roundtrip(messages=200, iters=10), 500.0),
    ]
    for name, ms, limit in checks:
        assert ms < limit, f"{name} 超阈值: {ms:.3f}ms >= {limit}ms（灾难性回退？）"
        print(f"✅ perf {name}: {ms:.3f} ms（阈值 {limit} ms）")
    print("性能冒烟通过（宽松阈值——仅防灾难性回退）")


if __name__ == "__main__":
    setup_stdout()
    test_perf_smoke()
