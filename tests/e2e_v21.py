"""V2.1 端到端体验测试（Playwright）：
登录 → 研究总览 → 公司列表 → 公司概览 → 财务分析 → 承诺追踪 → 券商观点
→ 研究材料 → 阅读器（PDF/检索/跳页）→ AI 对话（md渲染+引用）→ 任务中心 → 深色/移动端。
截图输出 docs/screenshots/；控制台错误汇总输出，供自审修复。
"""
import asyncio
import pathlib
import sys

from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8001"
OUT = pathlib.Path(__file__).resolve().parents[1] / "docs" / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)

errors: list[str] = []


async def shot(page, name):
    await page.wait_for_timeout(700)
    await page.screenshot(path=str(OUT / f"{name}.png"), full_page=False)
    print(f"  📸 {name}")


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
        page = await ctx.new_page()
        page.on("console", lambda m: errors.append(f"[console.{m.type}] {m.text[:200]}")
                if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {str(e)[:300]}"))

        print("== 1. 登录 ==")
        await page.goto(BASE)
        await page.wait_for_selector("#loginMask:not([hidden])", timeout=8000)
        await page.fill("#loginUser", "demo")
        await page.fill("#loginPass", "deepread2026")
        await page.click("#loginForm button")
        await page.wait_for_selector("#appShell:not([hidden])", timeout=8000)
        await shot(page, "01_login")

        print("== 2. 研究总览 ==")
        await page.wait_for_timeout(1500)
        await shot(page, "02_dashboard")

        print("== 3. 公司列表 ==")
        await page.click('[data-route="/companies"]')
        await page.wait_for_timeout(1200)
        await shot(page, "03_companies")

        # 选一家有数据的公司（取表格第一行）
        row = page.locator("#coTable tr.clickable").first
        if await row.count():
            code = await row.get_attribute("data-code")
            print(f"   → 进入公司 {code}")
            await row.click()
        else:
            code = None
            print("   ⚠ 无公司数据")
        await page.wait_for_timeout(1500)
        await shot(page, "04_company_overview")

        if code:
            print("== 4. 财务分析 ==")
            await page.click('[data-tab="financial"]')
            await page.wait_for_timeout(1800)
            await shot(page, "05_financial")

            print("== 5. 管理层承诺 ==")
            await page.click('[data-tab="promises"]')
            await page.wait_for_timeout(1200)
            await shot(page, "06_promises")

            print("== 6. 券商观点 ==")
            await page.click('[data-tab="brokers"]')
            await page.wait_for_timeout(1500)
            await shot(page, "07_brokers")

            print("== 7. 研究材料 ==")
            await page.click('[data-tab="materials"]')
            await page.wait_for_timeout(1200)
            await shot(page, "08_materials")

            print("== 8. AI 对话 ==")
            await page.click('[data-tab="chat"]')
            await page.wait_for_timeout(1000)
            # 找一个已深读文档对应的 doc 打开阅读器（点材料 Tab 第一行的阅读按钮太间接，
            # 直接通过 API 拿一个 doc_id）
            doc_id = await page.evaluate("""async () => {
                const t = localStorage.getItem('dr_token');
                const r = await fetch('/api/companies', {headers:{Authorization:'Bearer '+t}});
                const comps = await r.json();
                for (const c of comps) {
                    const r2 = await fetch(`/api/company/${c.code}/materials`,
                        {headers:{Authorization:'Bearer '+t}});
                    const mats = await r2.json();
                    const m = mats.find(m => m.pages > 0);
                    if (m) return m.doc_id;
                }
                return null;
            }""")
            print(f"   阅读器目标 doc: {doc_id}")

            if doc_id:
                pg2 = await ctx.new_page()
                pg2.on("pageerror", lambda e: errors.append(f"[reader.pageerror] {str(e)[:300]}"))
                await pg2.goto(f"{BASE}/reader.html?doc={doc_id}")
                await pg2.wait_for_timeout(4000)
                await shot(pg2, "09_reader_pdf")
                # 全文检索
                await pg2.fill("#rdSearch", "收入")
                await pg2.click("#rdSearchBtn")
                await pg2.wait_for_timeout(1200)
                await shot(pg2, "10_reader_search")
                # 点检索结果跳页
                first_hit = pg2.locator("#rdResults .sr-item").first
                if await first_hit.count():
                    await first_hit.click()
                    await pg2.wait_for_timeout(900)
                    await shot(pg2, "11_reader_jump")
                # 文档问答
                await pg2.fill("#rdChatInput", "这份报告的核心结论是什么？")
                await pg2.click("#rdChatSend")
                await pg2.wait_for_timeout(6000)
                await shot(pg2, "12_reader_chat")
                await pg2.close()

            print("== 9. 回到对话 Tab ==")
            await page.wait_for_timeout(2000)
            await shot(page, "13_company_chat")
            # 发一个问题验证 md 渲染与引用（LLM 长回答需要更久）
            await page.fill("#chInput", "有哪些承诺还没兑现？")
            await page.keyboard.press("Enter")
            for _ in range(12):  # 最多等 60s
                await page.wait_for_timeout(5000)
                thinking = await page.locator(".msg-ai", has_text="生成中").count()
                if not thinking:
                    break
            await page.evaluate("document.querySelector('#chLog').scrollTop = 1e9")
            await page.wait_for_timeout(500)
            await shot(page, "14_chat_answer")

        print("== 10. 全局助手 / 文档库 / 承诺追踪 / 任务中心 ==")
        await page.goto(f"{BASE}/#docs")
        await page.wait_for_timeout(1500)
        await shot(page, "15_docs")
        await page.goto(f"{BASE}/#promises")
        await page.wait_for_timeout(1500)
        await shot(page, "16_promises_global")
        await page.goto(f"{BASE}/#tasks")
        await page.wait_for_timeout(1500)
        await shot(page, "17_tasks")
        await page.goto(f"{BASE}/#assistant")
        await page.wait_for_timeout(1200)
        await shot(page, "18_assistant")

        print("== 11. 深色主题 ==")
        await page.evaluate("() => { document.documentElement.dataset.theme='dark'; }")
        await page.goto(f"{BASE}/#/")
        await page.wait_for_timeout(1800)
        await shot(page, "19_dark")

        print("== 12. 移动端 ==")
        mob = await ctx.new_page()
        await mob.set_viewport_size({"width": 390, "height": 844})
        await mob.goto(f"{BASE}/#/")
        await mob.wait_for_timeout(1500)
        await shot(mob, "20_mobile")
        await mob.close()

        await browser.close()

    print("\n==== 控制台/页面错误汇总 ====")
    uniq = sorted(set(errors))
    for e in uniq[:40]:
        print(" ", e)
    if not uniq:
        print("  无错误 🎉")
    print(f"\n截图目录: {OUT}")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
