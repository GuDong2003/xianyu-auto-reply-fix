"""订单详情抓取器关闭超时与结果保护回归测试。"""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from utils.order_detail_fetcher import OrderDetailFetcher, fetch_order_detail_simple


class _HangCloser:
    def __init__(self):
        self.called = 0

    async def close(self):
        self.called += 1
        await asyncio.Event().wait()

    async def stop(self):
        self.called += 1
        await asyncio.Event().wait()


class _FastCloser:
    def __init__(self, *, fail: bool = False):
        self.called = 0
        self.fail = fail

    async def close(self):
        self.called += 1
        if self.fail:
            raise RuntimeError("close error")

    async def stop(self):
        self.called += 1
        if self.fail:
            raise RuntimeError("stop error")


class OrderDetailCloseResilienceTests(unittest.IsolatedAsyncioTestCase):
    def _make_fetcher(self) -> OrderDetailFetcher:
        fetcher = OrderDetailFetcher(cookie_string='unb=1; cookie2=2', headless=True, cookie_id_for_log='test')
        fetcher.CLOSE_STEP_TIMEOUT = 0.05
        fetcher.PLAYWRIGHT_STOP_TIMEOUT = 0.05
        fetcher.CLOSE_TOTAL_TIMEOUT = 0.3
        fetcher._active_order_id = 'ord_123'
        return fetcher

    async def test_close_continues_cleanup_when_page_close_hangs(self):
        """page.close() 僵死时应超时跳过，继续关闭 context/browser/playwright 且清空引用。"""
        fetcher = self._make_fetcher()
        page = _HangCloser()
        context = _FastCloser()
        browser = _FastCloser()
        playwright = _FastCloser()

        fetcher.page = page
        fetcher.context = context
        fetcher.browser = browser
        fetcher._playwright = playwright

        await asyncio.wait_for(fetcher.close(), timeout=0.5)

        self.assertEqual(page.called, 1)
        self.assertEqual(context.called, 1)
        self.assertEqual(browser.called, 1)
        self.assertEqual(playwright.called, 1)
        self.assertIsNone(fetcher.page)
        self.assertIsNone(fetcher.context)
        self.assertIsNone(fetcher.browser)
        self.assertIsNone(fetcher._playwright)
        self.assertEqual(fetcher._active_order_id, '')

    async def test_force_close_browser_also_enforces_timeouts(self):
        """_force_close_browser() 自身也必须受超时约束，不会因句柄僵死永久阻塞。"""
        fetcher = self._make_fetcher()
        page = _HangCloser()
        browser = _HangCloser()
        playwright = _HangCloser()

        fetcher.page = page
        fetcher.browser = browser
        fetcher._playwright = playwright

        await asyncio.wait_for(fetcher._force_close_browser(), timeout=0.5)

        self.assertEqual(page.called, 1)
        self.assertEqual(browser.called, 1)
        self.assertEqual(playwright.called, 1)
        self.assertIsNone(fetcher.page)
        self.assertIsNone(fetcher.browser)
        self.assertIsNone(fetcher._playwright)
        self.assertEqual(fetcher._active_order_id, '')

    async def test_fetch_order_detail_simple_preserves_result_on_close_error(self):
        """close() 抛异常时不覆盖已抓到的订单详情。"""
        expected = {'order_id': 'ord_1', 'order_status': 'pending_ship', 'amount': '9.90'}

        with patch.object(OrderDetailFetcher, 'init_browser', new=AsyncMock(return_value=True)), \
             patch.object(OrderDetailFetcher, 'fetch_order_detail', new=AsyncMock(return_value=expected)), \
             patch.object(OrderDetailFetcher, 'close', new=AsyncMock(side_effect=RuntimeError('boom'))):
            actual = await fetch_order_detail_simple('ord_1', 'unb=1', force_refresh=True)

        self.assertEqual(actual, expected)

    async def test_fetch_order_detail_simple_preserves_result_when_close_hangs(self):
        """即使 close() 整体僵死，外层总超时也能兜底并返回已抓到的订单详情。"""
        expected = {'order_id': 'ord_2', 'order_status': 'pending_ship', 'amount': '19.90'}

        async def _hang_close(self):
            await asyncio.Event().wait()

        with patch.object(OrderDetailFetcher, 'CLOSE_TOTAL_TIMEOUT', 0.05), \
             patch.object(OrderDetailFetcher, 'init_browser', new=AsyncMock(return_value=True)), \
             patch.object(OrderDetailFetcher, 'fetch_order_detail', new=AsyncMock(return_value=expected)), \
             patch.object(OrderDetailFetcher, 'close', new=_hang_close):
            actual = await asyncio.wait_for(
                fetch_order_detail_simple('ord_2', 'unb=1', force_refresh=True),
                timeout=0.5,
            )

        self.assertEqual(actual, expected)


if __name__ == '__main__':
    unittest.main()
