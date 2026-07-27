import asyncio
import json
import sqlite3
import random
import time
from pathlib import Path
from playwright.async_api import async_playwright

DB_PATH = Path("./puter.db")

class TokenManager:
    def __init__(self, pool_size=3):
        self.pool_size = pool_size
        self.is_running = False

    def _get_active_tokens(self):
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT auth_token FROM accounts WHERE status = 'active' AND auth_token IS NOT NULL")
        tokens = [row[0] for row in cursor.fetchall()]
        conn.close()
        return tokens

    def _save_token(self, token: str):
        if not token:
            return
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        # 检查是否已存在
        cursor.execute("SELECT id FROM accounts WHERE auth_token = ?", (token,))
        if not cursor.fetchone():
            # 使用随机ID作为名字
            name = f"auto_{random.randint(1000,9999)}"
            cursor.execute(
                "INSERT INTO accounts (name, display_name, account_type, status, is_active, auth_token, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
                (name, f"Auto Pool {name}", 'puter', 'active', 1, token)
            )
            conn.commit()
            print(f"[+] Saved new token: {token[:15]}...")
        conn.close()

    async def _fetch_single_token(self, playwright):
        """启动一个无头浏览器实例抓取匿名 Token"""
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={'width': 1280, 'height': 720}
        )
        page = await context.new_page()

        token = None
        try:
            # 监听响应，从请求头或响应中抓取
            async def handle_request(request):
                nonlocal token
                if "api.puter.com/drivers/call" in request.url:
                    headers = await request.all_headers()
                    if "authorization" in headers:
                        token = headers["authorization"].replace("Bearer ", "")

            page.on("request", handle_request)

            # 触发匿名登录流程：访问主页并尝试发起一个微小请求
            await page.goto("https://puter.com/", wait_until="domcontentloaded")

            # 尝试通过 JS 强制触发一次匿名认证（如果 Puter 支持）
            await page.evaluate("""() => {
                if (typeof puter !== 'undefined' && puter.auth) {
                    return puter.auth.signInAnonymously();
                }
            }""")

            # 等待 token 出现在 localStorage
            for _ in range(20):
                await asyncio.sleep(1)
                storage = await page.evaluate("() => JSON.stringify(localStorage)")
                try:
                    storage_dict = json.loads(storage)
                    for k, v in storage_dict.items():
                        if v.startswith("eyJ") and len(v) > 100:
                            token = v
                            break
                except:
                    pass
                if token:
                    break
        except Exception as e:
            print(f"[-] Error fetching token: {e}")
        finally:
            await browser.close()

        return token

    async def maintain_pool(self):
        """主循环：维持 Token 池数量"""
        self.is_running = True
        async with async_playwright() as p:
            while self.is_running:
                active_tokens = self._get_active_tokens()
                needed = self.pool_size - len(active_tokens)

                if needed > 0:
                    print(f"[*] Pool low ({len(active_tokens)}/{self.pool_size}). Fetching {needed} new tokens...")
                    tasks = [self._fetch_single_token(p) for _ in range(needed)]
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    for token in results:
                        if isinstance(token, str):
                            self._save_token(token)

                # 每隔 30 分钟检查并刷新一次池子（匿名 Token 有效期通常较短）
                await asyncio.sleep(1800)

    def stop(self):
        self.is_running = False

if __name__ == "__main__":
    manager = TokenManager(pool_size=5) # 维持 5 个 Token 的池子
    try:
        asyncio.run(manager.maintain_pool())
    except KeyboardInterrupt:
        manager.stop()
