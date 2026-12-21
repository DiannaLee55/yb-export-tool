"""
[已整合] 全部分组导出逻辑已合并进 export_group.py 的模式 C。

本文件保留为向后兼容入口，等价于：
    python export_group.py --mode all
    python export_group.py --mode all --dry-run

请优先使用新的统一入口：
    python export_group.py --mode group   # 模式 B：指定分组
    python export_group.py --mode all     # 模式 C：所有分组
    python export_ungrouped.py            # 模式 A：未分组
"""
import argparse
import asyncio

from export_group import run_all


def main():
    ap = argparse.ArgumentParser(
        description="[兼容入口] 全部分组导出，已整合到 export_group.py --mode all"
    )
    ap.add_argument("--dry-run", action="store_true", help="只列出分组与会话，不导出")
    args = ap.parse_args()
    asyncio.run(run_all(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
