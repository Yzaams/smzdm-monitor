"""什么值得买价格监控入口。"""
from __future__ import annotations

import sys

# 本地运行时不生成 __pycache__ 缓存文件
sys.dont_write_bytecode = True

from smzdm_watch import app, selftest


def main() -> None:
    if "--self-test" in sys.argv:
        selftest.run_self_test()
        return
    app.main()


if __name__ == "__main__":
    main()
