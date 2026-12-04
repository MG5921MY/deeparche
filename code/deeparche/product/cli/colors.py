"""
CLI ANSI 颜色常量（单源——2026-08-14 P3 边角清理）。

背景：DIM/BOLD/CYAN/GREEN/YELLOW/RED/RESET 曾在 commands.py/renderer.py/
main.py/picker.py 四文件重复定义（值相同、维护四处——漂移风险）。

使用：
    from deeparche.product.cli.colors import DIM, BOLD, CYAN, GREEN, YELLOW, RED, RESET
"""

from __future__ import annotations

DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
