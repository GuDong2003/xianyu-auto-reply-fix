"""PR #159 回归测试：详情抓取浏览器并发安全复用、引用计数重建、空闲/停号回收与白屏防误落库。"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from loguru import logger


class _FakeLocator:
    def __init__(self, selector, *, count_val=0, visible=True, clicked_log=None):
        self.selector = selector
        self._count_val = count_val
        self._visible = visible
        self._clicked_log = clicked_log if clicked_log is not None else []
        self.first = self

    async def count(self):
        return self._count_val

    async def is_visible(self):
        return self._visible

    async def click(self, timeout=1500, force=False):
        self._clicked_log.append((self.selector, force))


class _FakePage:
    def __init__(self, context, item_bodies, *, delay=0.0, visible_expand=None, clicked_log=None):
        self.context = context
        self.item_bodies = item_bodies
        self.delay = delay
        self.visible_expand = visible_expand or {}
        self.clicked_log = clicked_log if clicked_log is not None else []
        self.current_item_id = None
        self.closed = False

    async def goto(self, url, wait_until="domcontentloaded", timeout=20000):
        if self.context.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        self.current_item_id = url.split("id=")[-1]
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.context.closed:
            raise RuntimeError("Context closed mid-navigation!")

    async def inner_text(self, selector):
        if self.context.closed:
            raise RuntimeError("Context closed mid-read!")
        return self.item_bodies.get(self.current_item_id, "")

    def locator(self, selector):
        cfg = self.visible_expand.get(selector)
        if cfg:
            return _FakeLocator(selector, count_val=1, visible=cfg.get("visible", True), clicked_log=self.clicked_log)
        return _FakeLocator(selector, count_val=0, visible=False, clicked_log=self.clicked_log)

    async def evaluate(self, script):
        return None

    async def wait_for_selector(self, selector, timeout=1500):
        raise TimeoutError("no specific selector")

    async def query_selector(self, selector):
        return None

    async def eval_on_selector_all(self, selector, script):
        return []

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self, browser, item_bodies, **page_kwargs):
        self.browser = browser
        self.item_bodies = item_bodies
        self.page_kwargs = page_kwargs
        self.closed = False
        self.cookies_added = []

    async def add_cookies(self, cookies):
        if self.closed:
            raise RuntimeError("Context closed")
        self.cookies_added.append(cookies)

    async def new_page(self):
        if self.closed:
            raise RuntimeError("Context closed")
        return _FakePage(self, self.item_bodies, **self.page_kwargs)

    async def close(self):
        self.closed = True


class _FakeBrowser:
    def __init__(self, item_bodies, **page_kwargs):
        self.item_bodies = item_bodies
        self.page_kwargs = page_kwargs
        self.connected = True
        self.closed = False

    def is_connected(self):
        return self.connected and not self.closed

    async def new_context(self, **kwargs):
        return _FakeContext(self, self.item_bodies, **self.page_kwargs)

    async def close(self):
        self.closed = True
        self.connected = False


class _FakePlaywrightFactory:
    def __init__(self, item_bodies, **page_kwargs):
        self.item_bodies = item_bodies
        self.page_kwargs = page_kwargs
        self.launch_count = 0
        self.stop_count = 0
        self.browsers = []

    def __call__(self):
        factory = self

        class _Starter:
            async def start(self_inner):
                await asyncio.sleep(0.02)

                class _Chromium:
                    async def launch(self_c, headless=True, args=None):
                        factory.launch_count += 1
                        browser = _FakeBrowser(factory.item_bodies, **factory.page_kwargs)
                        factory.browsers.append(browser)
                        return browser

                class _PW:
                    chromium = _Chromium()

                    async def stop(self_pw):
                        factory.stop_count += 1

                return _PW()

        return _Starter()


class DetailBrowserReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_dir = cls.repo_root / ".agent-cache" / "test"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_dir)))
        cls.stack.enter_context(mock.patch.object(sys, "path", [str(cls.repo_root), *sys.path]))
        cls.stack.enter_context(chdir(cls.temp_dir))
        cls.stack.enter_context(mock.patch.dict(os.environ, {
            "DB_PATH": str(Path(cls.temp_dir) / "init-pr159.db"),
            "SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
            "SQL_LOG_ENABLED": "false",
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, "_log"))
        cls.xaa = importlib.import_module("XianyuAutoAsync")

    def _make_live(self, *, idle_timeout=600, max_uses=10):
        live = self.xaa.XianyuLive.__new__(self.xaa.XianyuLive)
        live.cookie_id = "acc_detail_test"
        live.cookies_str = "unb=123; _m_h5_tk=tok_1"
        live.session = None
        live._safe_str = lambda v: str(v)
        live._detail_playwright = None
        live._detail_browser = None
        live._detail_context = None
        live._detail_browser_last_used = 0.0
        live._detail_context_uses = 0
        live._detail_browser_lock = None
        live._detail_active_pages = 0
        live._detail_browser_needs_reset = False
        live._detail_browser_idle_task = None
        live._detail_browser_idle_timeout = idle_timeout
        live._detail_browser_max_uses = max_uses
        return live

    def test_concurrent_fetches_launch_single_browser_and_defer_recycle_until_idle(self):
        """3个并发抓取只起1个浏览器；达到 max_uses 时不会把并发中页面关崩，等全部归还后再重建。"""
        bodies = {
            "1": "商品详情一：成色很好功能正常支持验货",
            "2": "商品详情二：全新未拆封带原装配件",
            "3": "商品详情三：自用九九新无划痕顺丰包邮",
            "4": "商品详情四：重建后的新上下文抓取内容",
        }
        factory = _FakePlaywrightFactory(bodies, delay=0.05)
        live = self._make_live(idle_timeout=60, max_uses=2)

        async def _run():
            fake_mod = mock.MagicMock(async_playwright=factory)
            with mock.patch.dict(sys.modules, {"playwright.async_api": fake_mod}):
                # 第一批 3 并发：只应启动 1 个浏览器；第 2 个达到 max_uses 时不许打断第 1/3 个页面
                res = await asyncio.gather(
                    live._fetch_item_detail_from_browser("1"),
                    live._fetch_item_detail_from_browser("2"),
                    live._fetch_item_detail_from_browser("3"),
                )
                self.assertEqual(res, [bodies["1"], bodies["2"], bodies["3"]])
                self.assertEqual(factory.launch_count, 1)
                # 3 个页面都归还后，因已超 max_uses=2，应自动关闭旧浏览器等待重建
                self.assertIsNone(live._detail_browser)
                self.assertEqual(factory.stop_count, 1)

                # 下一次抓取启动第 2 个全新浏览器
                res4 = await live._fetch_item_detail_from_browser("4")
                self.assertEqual(res4, bodies["4"])
                self.assertEqual(factory.launch_count, 2)
                self.assertIsNotNone(live._detail_browser)

                # 账号停止调用 close_session() 必须立即回收浏览器并停止 playwright
                await live.close_session()
                self.assertIsNone(live._detail_browser)
                self.assertEqual(factory.stop_count, 2)

        asyncio.run(_run())

    def test_idle_timer_automatically_closes_browser(self):
        """批量同步结束且空闲超时后，自动关闭常驻浏览器释放内存，不依赖下次调用触发。"""
        bodies = {"10": "商品详情十：空闲超时后应自动释放浏览器内存"}
        factory = _FakePlaywrightFactory(bodies)
        live = self._make_live(idle_timeout=0.05, max_uses=10)

        async def _run():
            fake_mod = mock.MagicMock(async_playwright=factory)
            with mock.patch.dict(sys.modules, {"playwright.async_api": fake_mod}):
                res = await live._fetch_item_detail_from_browser("10")
                self.assertEqual(res, bodies["10"])
                self.assertIsNotNone(live._detail_browser)
                await asyncio.sleep(0.15)
                self.assertIsNone(live._detail_browser)
                self.assertEqual(factory.stop_count, 1)

        asyncio.run(_run())

    def test_blank_page_returns_empty_and_resets_browser_for_retry(self):
        """白屏/无正文返回空串（不返回“无详情”污染数据库），且触发上下文重置便于重试恢复。"""
        bodies = {"99": "   "}
        factory = _FakePlaywrightFactory(bodies)
        live = self._make_live(idle_timeout=60, max_uses=10)

        async def _run():
            fake_mod = mock.MagicMock(async_playwright=factory)
            with mock.patch.dict(sys.modules, {"playwright.async_api": fake_mod}), \
                 mock.patch.object(asyncio, "sleep", new=mock.AsyncMock()):
                res = await live._fetch_item_detail_from_browser("99")
                self.assertEqual(res, "")
                self.assertIsNone(live._detail_browser)
                self.assertEqual(factory.stop_count, 1)

        asyncio.run(_run())

    def test_expand_click_uses_exact_visible_match_and_ignores_loose_more_text(self):
        """展开按钮仅精确点击可见的“展开全文”等文案，不匹配宽泛的“更多”或不可见元素。"""
        clicked = []
        visible_expand = {
            'text="展开查看全部"': {"visible": False},
            'text="展开全文"': {"visible": True},
            'text=更多': {"visible": True},
        }
        page = _FakePage(
            context=mock.MagicMock(closed=False),
            item_bodies={},
            visible_expand=visible_expand,
            clicked_log=clicked,
        )
        live = self._make_live()

        async def _run():
            with mock.patch.object(asyncio, "sleep", new=mock.AsyncMock()):
                ok = await live._click_expand_full_text(page)
            self.assertTrue(ok)
            self.assertEqual(clicked, [('text="展开全文"', False)])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
