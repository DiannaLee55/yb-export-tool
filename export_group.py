"""
腾讯元宝 - 分组对话导出（整合版：模式 B 指定分组 / 模式 C 全部分组）
适配 2026-12 新版侧边栏框架（yb-projects-section--new-framework）

用法：
  python export_group.py                        # 模式 B：导出「手动点开的那个分组」（默认，向后兼容）
  python export_group.py --mode group           # 同上（显式指定）
  python export_group.py --mode all             # 模式 C：自动展开所有分组并全部导出
  python export_group.py --mode all --dry-run   # 模式 C 干跑：只列举分组与会话，不导出

  --max-retry N       模式 B 专用：无新会话时最多滚动重试次数（默认 10）
                      推荐值：ceil(会话数/10)+1（如 10 条→2，66 条→8）
  --dry-run           模式 C 专用：只列出分组与会话，不导出

模式 A（未分组对话）仍使用 export_ungrouped.py：python export_ungrouped.py

命名规律（与整合前完全一致）：
  模式 B -> 元宝分组全量备份_MMDD_HHMM.md
  模式 C -> 元宝全部分组备份_MMDD_HHMM.md

【设计说明】
  - 新版侧边栏中会话卡片与分组项 DOM 平级、无归属属性，projectId 也无法区分分组；
    故模式 C 采用「展开全部分组 + 点尽更多会话 + 按会话 URL id 去重」的稳妥策略，
    保证所有分组的会话不遗漏、不重复。
  - 消息抓取选择器（data-conv-idx / .hyc-common-markdown）未改版，仍然有效。
"""
import argparse
import asyncio
import os
import time
from urllib.parse import urlparse

from playwright.async_api import async_playwright

# --- 配置 ---
USER_DATA_PATH = os.path.join(os.getcwd(), "browser_session")
HOME = "https://yuanbao.tencent.com/"
RUN_TAG = time.strftime("%m%d_%H%M")
GROUP_EXPORT_FILE = f"元宝分组全量备份_{RUN_TAG}.md"   # 模式 B
ALL_EXPORT_FILE = f"元宝全部分组备份_{RUN_TAG}.md"     # 模式 C

# --- 选择器（新版框架）---
TOP_SEL = (
    ".yb-projects-section__item:"
    "not(.yb-projects-section__item--child):not(.yb-projects-section__more)"
)
CHILD_SEL = (
    ".yb-projects-section__item--child:not(.yb-projects-section__more-sessions)"
)
TITLE_SEL = ".yb-projects-section__item-name"
HIT_SEL = ".yb-projects-section__item-hit"
MORE_BTN_SEL = ".yb-projects-section__more-btn"
MORE_SESSION_SEL = ".yb-projects-section__more-sessions"
MSG_ITEM_SEL = ".agent-chat__list__item[data-conv-idx]"
CHAT_CONTAINER_SEL = ".agent-chat__list__content"


def parse_args():
    parser = argparse.ArgumentParser(
        description="腾讯元宝分组对话导出（B: 指定分组 / C: 全部）"
    )
    parser.add_argument(
        "--mode",
        choices=["group", "all"],
        default="group",
        help="group=模式B(手动点开一个分组，默认)；all=模式C(自动导出所有分组)",
    )
    parser.add_argument(
        "--max-retry",
        type=int,
        default=10,
        help="模式B专用：无新会话时最多滚动重试次数（默认 10）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="模式C专用：只列出分组与会话，不导出",
    )
    return parser.parse_args()


# ---------------- 公共工具 ----------------
def conv_id(url: str) -> str:
    """从会话 URL 中取出会话 id，用于去重。"""
    parts = [p for p in urlparse(url).path.split("/") if p]
    return parts[-1] if len(parts) >= 3 else url


async def elem_text(el) -> str:
    t = await el.query_selector(TITLE_SEL)
    return (await t.inner_text()).strip() if t else (await el.inner_text()).strip()


async def get_names(page, selector) -> list:
    out = []
    for el in await page.query_selector_all(selector):
        n = await elem_text(el)
        if n and n not in out:
            out.append(n)
    return out


async def click_by_name(page, selector, name) -> bool:
    for el in await page.query_selector_all(selector):
        if await elem_text(el) == name:
            hit = await el.query_selector(HIT_SEL) or el
            try:
                await hit.scroll_into_view_if_needed(timeout=3000)
                await hit.click(force=True, timeout=5000)
                return True
            except Exception:
                return False
    return False


async def is_expanded(page, name) -> bool:
    for el in await page.query_selector_all(TOP_SEL):
        if await elem_text(el) == name:
            return "yb-projects-section__item--expanded" in (
                await el.get_attribute("class") or ""
            )
    return False


async def reveal_more_groups(page):
    """点一次显示隐藏分组；若点后出现新分组则再点，直到稳定（最多 3 次）。"""
    prev = len(await get_names(page, TOP_SEL))
    for _ in range(3):
        btn = await page.query_selector(MORE_BTN_SEL)
        if not btn:
            break
        try:
            await btn.click(force=True, timeout=3000)
        except Exception:
            break
        await asyncio.sleep(1.2)
        cur = len(await get_names(page, TOP_SEL))
        if cur == prev:
            break
        prev = cur


async def grab_messages(page, settle: float = 1.2) -> dict:
    """向上回溯抓取当前会话全量消息（含思考过程）。"""
    session = {}
    last_h, no_change = 0, 0
    while no_change < 3:
        msgs = await page.query_selector_all(MSG_ITEM_SEL)
        for msg in msgs:
            mid = await msg.get_attribute("data-conv-idx")
            if mid and mid not in session:
                spk = await msg.get_attribute("data-conv-speaker")
                role = "### [我]" if spk == "human" else "### [元宝]"
                thought_el = await msg.query_selector(
                    ".hyc-component-reasoner__think-content"
                )
                thought = ""
                if thought_el:
                    tt = (await thought_el.inner_text()).strip().replace("\n", "\n> ")
                    thought = f"> **思考过程：**\n> {tt}\n\n"
                txt_el = await msg.query_selector(
                    ".hyc-common-markdown"
                ) or await msg.query_selector(".agent-chat__bubble__content")
                txt = (await txt_el.inner_text()).strip() if txt_el else ""
                if txt:
                    session[mid] = f"{role}\n\n{thought}{txt}"
        await page.evaluate(
            f"if(document.querySelector('{CHAT_CONTAINER_SEL}')) "
            f"document.querySelector('{CHAT_CONTAINER_SEL}').scrollTop = 0"
        )
        await asyncio.sleep(settle)
        h = await page.evaluate(
            f"document.querySelector('{CHAT_CONTAINER_SEL}')?.scrollHeight || 0"
        )
        if h == last_h:
            no_change += 1
        else:
            no_change, last_h = 0, h
    return session


def write_session(f, title, session):
    """把一条会话按统一格式写入文件（B/C 共用）。"""
    f.write(f"\n## 会话: {title}\n" + "-" * 30 + "\n")
    for k in sorted(session.keys(), key=int):
        f.write(session[k] + "\n\n---\n")
    f.flush()


async def make_page(p):
    """启动持久化浏览器上下文，返回 (context, page)。"""
    context = await p.chromium.launch_persistent_context(
        user_data_dir=USER_DATA_PATH,
        headless=False,
        args=["--start-maximized"],
    )
    page = context.pages[0] if context.pages else await context.new_page()
    return context, page


# ---------------- 模式 B：指定分组 ----------------
async def run_group(max_retry: int):
    print(f"\n{'=' * 50}")
    print("模式 B：导出指定分组（需在浏览器里手动点开目标分组）")
    print(f"滚动重试上限: {max_retry} 次")
    print(f"输出文件: {GROUP_EXPORT_FILE}")
    print(f"{'=' * 50}")

    async with async_playwright() as p:
        context, page = await make_page(p)
        await page.goto(HOME)
        await page.wait_for_timeout(3000)

        print("\n" + "=" * 50)
        print("💡 操作提示：")
        print("1. 在浏览器左侧『分组』中，点开你想备份的分组。")
        print("2. 确认该分组内的会话名称已显示出来（可看到多个会话条目）。")
        print("=" * 50)
        input("👉 准备就绪后，请在终端按 [Enter] 开始...")

        processed_titles: set = set()
        retry_scroll_count = 0

        with open(GROUP_EXPORT_FILE, "w", encoding="utf-8") as f:
            f.write(
                f"# 元宝分组备份\n"
                f"导出时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            )

            while True:
                # 1. 扫描当前分组内已展开的子会话卡片
                cards = await page.query_selector_all(CHILD_SEL)
                target_card = None
                current_title = ""

                for card in cards:
                    title_node = await card.query_selector(TITLE_SEL)
                    title = (
                        (await title_node.inner_text()).strip() if title_node else ""
                    )
                    if title and title not in processed_titles:
                        target_card = card
                        current_title = title
                        break

                # 2. 无可处理会话 → 点「更多」并滚动重试
                if not target_card:
                    try:
                        more = await page.query_selector(MORE_BTN_SEL)
                        if more:
                            await more.click(timeout=2000)
                            await asyncio.sleep(1)
                    except Exception:
                        pass

                    if retry_scroll_count < max_retry:
                        print(
                            f"⏳ 未见新会话，尝试展开更多/滚动"
                            f" ({retry_scroll_count + 1}/{max_retry})..."
                        )
                        await page.mouse.move(400, 500)
                        await page.mouse.wheel(0, 800)
                        await asyncio.sleep(1.5)
                        retry_scroll_count += 1
                        continue
                    else:
                        print("✅ 多次重试后未发现新会话，任务结束。")
                        break

                # 3. 进入会话
                retry_scroll_count = 0
                processed_titles.add(current_title)
                print(f"🚀 [{len(processed_titles)}] 抓取中: {current_title}")

                try:
                    hit = await target_card.query_selector(HIT_SEL)
                    click_el = hit or target_card
                    await click_el.scroll_into_view_if_needed(timeout=3000)
                    await click_el.click(force=True, timeout=5000)
                    await asyncio.sleep(3)
                except Exception as e:
                    print(f"⚠️ 点击进入会话失败，跳过: {e}")
                    continue

                # 4. 抓取全量消息并写入
                session = await grab_messages(page, settle=1.5)
                write_session(f, current_title, session)
                print(f"   ✅ 已抓取 {len(session)} 条消息")

        print(f"\n✨ 导出完成！共处理 {len(processed_titles)} 条会话")
        print(f"📄 文件已保存: {GROUP_EXPORT_FILE}")
        await context.close()


# ---------------- 模式 C：全部 分组 ----------------
async def expand_all_and_load(page):
    """展开全部分组并点尽「更多会话」，收集所有会话标题。"""
    await page.goto(HOME)
    await page.wait_for_timeout(4500)
    await reveal_more_groups(page)
    groups = await get_names(page, TOP_SEL)

    # 逐个展开（点两次确保展开生效）
    for g in groups:
        await click_by_name(page, TOP_SEL, g)
        await asyncio.sleep(0.8)
        if not await is_expanded(page, g):
            await click_by_name(page, TOP_SEL, g)
        await asyncio.sleep(1.2)

    # 点尽所有「更多会话」，带停滞保护
    stagnant, last, clicks = 0, -1, 0
    while clicks < 60:
        await asyncio.sleep(1.5)
        cur = await page.locator(CHILD_SEL).count()
        btn = await page.query_selector(MORE_SESSION_SEL)
        if not btn:
            break
        if cur == last:
            stagnant += 1
            if stagnant >= 3:
                break
        else:
            stagnant = 0
        last = cur
        try:
            await btn.click(force=True, timeout=2000)
            clicks += 1
        except Exception:
            break
    await asyncio.sleep(1)
    return groups, await get_names(page, CHILD_SEL)


async def run_all(dry_run: bool):
    print(f"\n{'=' * 50}")
    print("模式 C：自动导出所有分组（无需手动点选）")
    if dry_run:
        print("干跑模式：只列举分组与会话，不导出")
    else:
        print(f"输出文件: {ALL_EXPORT_FILE}")
    print(f"{'=' * 50}")

    async with async_playwright() as p:
        context, page = await make_page(p)

        groups, sessions = await expand_all_and_load(page)
        print(f"\n发现 {len(groups)} 个分组: {groups}", flush=True)
        print(f"收集到 {len(sessions)} 个会话:", flush=True)
        for i, s in enumerate(sessions):
            print(f"  [{i+1}] {s}", flush=True)

        if dry_run:
            await context.close()
            return

        seen, done, failed = set(), 0, []
        with open(ALL_EXPORT_FILE, "w", encoding="utf-8") as f:
            f.write(
                f"# 元宝全部分组备份\n"
                f"导出时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"分组: {', '.join(groups)}\n"
                f"会话总数: {len(sessions)}\n"
            )
            for i, name in enumerate(sessions):
                if not await click_by_name(page, CHILD_SEL, name):
                    print(f"  ⚠️ [{i+1}/{len(sessions)}] 点击失败: {name}", flush=True)
                    failed.append(name)
                    continue
                await asyncio.sleep(2.5)
                cid = conv_id(page.url)
                if cid in seen:
                    print(f"  ⏭️ [{i+1}/{len(sessions)}] {name}（重复，跳过）", flush=True)
                    continue
                seen.add(cid)

                session = await grab_messages(page)
                write_session(f, name, session)
                done += 1
                print(
                    f"  ✅ [{i+1}/{len(sessions)}] {name}: {len(session)} 条",
                    flush=True,
                )

        print(f"\n✨ 完成：导出 {done} 个会话 -> {ALL_EXPORT_FILE}", flush=True)
        if failed:
            print(f"⚠️ 点击失败（未导出）: {failed}", flush=True)
        await context.close()


if __name__ == "__main__":
    args = parse_args()
    if args.mode == "all":
        asyncio.run(run_all(dry_run=args.dry_run))
    else:
        asyncio.run(run_group(max_retry=args.max_retry))
