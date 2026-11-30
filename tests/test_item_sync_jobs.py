"""商品全量同步解耦、后台任务与进度接口回归测试。"""

import ast
import asyncio
import importlib
from pathlib import Path
import sys
import time
from types import MethodType, ModuleType, SimpleNamespace
from typing import Any, Dict
import unittest
from unittest import mock

from fastapi import Depends, FastAPI, HTTPException
import httpx
from loguru import logger

from utils.item_sync import sync_all_item_pages
from utils.item_sync_jobs import ItemSyncJobs


def make_page(ids, **extra):
    return {
        'success': True,
        'items': [{'id': str(item_id), 'title': f'商品 {item_id}'} for item_id in ids],
        'saved_count': len(ids),
        **extra,
    }


class DecoupledItemSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mock.Mock()
        self.db.reconcile_item_listing.return_value = 1
        self.enterContext(mock.patch('utils.item_sync.asyncio.sleep', new=mock.AsyncMock()))
        self.enterContext(mock.patch.object(logger, '_log'))

    async def test_fetches_all_61_items_before_refreshing_details_once(self):
        events = []
        progress_updates = []
        all_ids = [f'item-{i}' for i in range(1, 62)]

        async def get_page(page_number, page_size, **kwargs):
            events.append(('page', page_number, page_size, kwargs))
            start = (page_number - 1) * page_size
            chunk = all_ids[start:start + page_size]
            return make_page(chunk, has_next=start + page_size < len(all_ids), total_count=len(all_ids))

        async def refresh_details(items, force_refresh=False, on_progress=None):
            events.append(('details', len(items), force_refresh))
            self.db.reconcile_item_listing.assert_called_once()
            if on_progress:
                await on_progress({'processed': len(items), 'success': len(items), 'total': len(items)})
            return {'total': len(items), 'processed': len(items), 'success': len(items), 'enabled': True}

        runtime = SimpleNamespace(
            cookie_id='shop-account',
            get_item_list_info=mock.AsyncMock(side_effect=get_page),
            refresh_items_details=mock.AsyncMock(side_effect=refresh_details),
        )

        result = await sync_all_item_pages(
            runtime,
            self.db,
            page_size=20,
            sync_item_details=True,
            on_progress=lambda update: progress_updates.append(dict(update)),
        )

        self.assertTrue(result['success'])
        self.assertEqual(result['total_count'], 61)
        self.assertEqual(result['total_pages'], 4)
        self.assertEqual(result['detail_total'], 61)
        self.assertEqual(result['detail_success'], 61)
        # 必须先以 fetch_item_details=False 拉完 4 页，最后才统一刷一次详情。
        self.assertEqual(len(events), 5)
        for idx, page_num in enumerate((1, 2, 3, 4)):
            self.assertEqual(
                events[idx],
                ('page', page_num, 20, {'sync_item_details': False, 'fetch_item_details': False}),
            )
        self.assertEqual(events[-1], ('details', 61, True))
        self.assertTrue(any(u.get('stage') == 'fetching' and u.get('total_pages') == 4 for u in progress_updates))
        self.assertTrue(any(u.get('stage') == 'details' and u.get('list_complete') is True for u in progress_updates))

    async def test_retry_round_never_triggers_details_until_complete_snapshot(self):
        attempt = 0

        async def get_page(page_number, page_size, **kwargs):
            nonlocal attempt
            if page_number == 1:
                attempt += 1
            if attempt == 1:
                if page_number == 1:
                    return make_page(['a', 'b'], has_next=True, total_count=3)
                return make_page(['a'], has_next=False, total_count=3)  # 重复 ID 触发重试
            if page_number == 1:
                return make_page(['a', 'b'], has_next=True, total_count=3)
            return make_page(['c'], has_next=False, total_count=3)

        runtime = SimpleNamespace(
            cookie_id='shop-account',
            get_item_list_info=mock.AsyncMock(side_effect=get_page),
            refresh_items_details=mock.AsyncMock(
                return_value={'total': 3, 'processed': 3, 'success': 3, 'enabled': True}
            ),
        )

        result = await sync_all_item_pages(runtime, self.db, page_size=2, sync_item_details=True)
        self.assertTrue(result['success'])
        self.assertEqual(result['attempts'], 2)
        runtime.refresh_items_details.assert_awaited_once()

    async def test_detail_refresh_error_preserves_completed_list_sync(self):
        runtime = SimpleNamespace(
            cookie_id='shop-account',
            get_item_list_info=mock.AsyncMock(return_value=make_page(['a', 'b'], has_next=False, total_count=2)),
            refresh_items_details=mock.AsyncMock(side_effect=RuntimeError('browser crashed')),
        )

        result = await sync_all_item_pages(runtime, self.db, page_size=20, sync_item_details=True)
        self.assertTrue(result['success'])
        self.assertEqual(result['total_count'], 2)
        self.assertIn('detail_error', result)
        self.db.reconcile_item_listing.assert_called_once()

    async def test_non_detail_sync_skips_deferred_detail_refresh(self):
        runtime = SimpleNamespace(
            cookie_id='shop-account',
            get_item_list_info=mock.AsyncMock(return_value=make_page(['a'], has_next=False, total_count=1)),
            refresh_items_details=mock.AsyncMock(),
        )

        result = await sync_all_item_pages(runtime, self.db, page_size=20, sync_item_details=False)
        self.assertTrue(result['success'])
        runtime.refresh_items_details.assert_not_awaited()
        runtime.get_item_list_info.assert_awaited_once_with(
            1, 20, sync_item_details=False, fetch_item_details=False,
        )


class ItemPageFallbackParsingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / 'XianyuAutoAsync.py'
        tree = ast.parse(source.read_text())
        live = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'XianyuLive')
        method = next(n for n in live.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'get_item_list_info')
        self.database = mock.Mock()
        self.database.mark_items_listed.return_value = 1
        namespace = {
            'logger': mock.Mock(), 'time': time, 'json': importlib.import_module('json'),
            'asyncio': SimpleNamespace(sleep=mock.AsyncMock()), 'db_manager': self.database,
            'normalize_item_list_page_size': lambda size: size,
            'trans_cookies': lambda _: {'_m_h5_tk': 'synthetic_123'},
            'generate_sign': lambda *args: 'synthetic-sign', 'print': lambda *args: None,
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), 'exec'), namespace)
        self.response = SimpleNamespace(headers={}, json=mock.AsyncMock())
        context = mock.MagicMock()
        context.__aenter__ = mock.AsyncMock(return_value=self.response)
        self.runtime = SimpleNamespace(
            session=SimpleNamespace(post=mock.Mock(return_value=context)),
            cookies_str='synthetic-cookie', cookie_id='a', myid='synthetic-user',
            _apply_response_cookie_updates=mock.AsyncMock(return_value=False),
            save_items_list_to_db=mock.AsyncMock(return_value=1), _safe_str=str,
            _mask_secret_value=lambda *args, **kwargs: '[redacted]',
        )
        self.runtime.get_item_list_info = MethodType(namespace['get_item_list_info'], self.runtime)

    async def test_falls_back_to_detail_params_item_id_and_forwards_fetch_flag(self):
        self.response.json.return_value = {
            'ret': ['SUCCESS::调用成功'],
            'data': {
                'cardList': [{
                    'cardData': {
                        'id': '',
                        'title': '鱼小铺测试商品',
                        'detailParams': {'itemId': '99887766'},
                    },
                }],
                'nextPage': False,
            },
        }
        result = await self.runtime.get_item_list_info(1, 20, fetch_item_details=False)
        self.assertTrue(result['success'])
        self.assertEqual(result['items'][0]['id'], '99887766')
        self.runtime.save_items_list_to_db.assert_awaited_once()
        self.assertEqual(
            self.runtime.save_items_list_to_db.await_args.kwargs,
            {'sync_item_details': False, 'fetch_item_details': False},
        )

    async def test_placeholder_zero_total_count_allows_full_61_item_yuxiaopu_sync(self):
        self.enterContext(mock.patch('utils.item_sync.asyncio.sleep', new=mock.AsyncMock()))
        self.enterContext(mock.patch.object(logger, '_log'))
        all_ids = [f'shop-item-{i}' for i in range(1, 62)]
        page_responses = []
        for page_idx in range(4):
            chunk = all_ids[page_idx * 20:(page_idx + 1) * 20]
            page_responses.append({
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'cardList': [{'cardData': {'id': item_id, 'title': f'商品 {item_id}'}} for item_id in chunk],
                    'nextPage': page_idx < 3,
                    'totalCount': 0,
                },
            })

        self.response.json.side_effect = page_responses
        self.runtime.save_items_list_to_db.side_effect = lambda items, **kwargs: len(items)
        self.database.mark_items_listed.side_effect = lambda cid, ids: len(list(ids))
        self.database.reconcile_item_listing.return_value = 0

        result = await sync_all_item_pages(self.runtime, self.database, page_size=20)
        self.assertTrue(result['success'])
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(result['total_pages'], 4)
        self.assertEqual(result['total_count'], 61)
        self.assertEqual([row['id'] for row in result['items']], all_ids)
        self.database.reconcile_item_listing.assert_called_once()
        self.assertEqual(self.database.reconcile_item_listing.call_args.args[1], set(all_ids))

    async def test_placeholder_zero_total_count_handles_exact_page_multiple_empty_tail_and_empty_store(self):
        self.enterContext(mock.patch('utils.item_sync.asyncio.sleep', new=mock.AsyncMock()))
        self.enterContext(mock.patch.object(logger, '_log'))
        self.runtime.save_items_list_to_db.side_effect = lambda items, **kwargs: len(items)
        self.database.mark_items_listed.side_effect = lambda cid, ids: len(list(ids))
        self.database.reconcile_item_listing.return_value = 0

        # 场景 1：恰好 60 件（20 的整数倍），第 4 页为空且返回 totalCount=0
        all_ids = [f'exact-{i}' for i in range(1, 61)]
        self.response.json.side_effect = [
            {
                'ret': ['SUCCESS::调用成功'],
                'data': {
                    'cardList': [{'cardData': {'id': item_id, 'title': item_id}} for item_id in all_ids[p * 20:(p + 1) * 20]],
                    'nextPage': True,
                    'totalCount': 0,
                },
            }
            for p in range(3)
        ] + [{
            'ret': ['SUCCESS::调用成功'],
            'data': {'cardList': [], 'nextPage': False, 'totalCount': 0},
        }]
        res_exact = await sync_all_item_pages(self.runtime, self.database, page_size=20)
        self.assertTrue(res_exact['success'])
        self.assertEqual(res_exact['total_count'], 60)
        self.assertEqual(res_exact['total_pages'], 4)

        # 场景 2：真正 0 件商品的空店（第 1 页为空、nextPage=False、totalCount=0）
        self.database.reconcile_item_listing.reset_mock()
        self.response.json.side_effect = [{
            'ret': ['SUCCESS::调用成功'],
            'data': {'cardList': [], 'nextPage': False, 'totalCount': 0},
        }]
        res_empty = await sync_all_item_pages(self.runtime, self.database, page_size=20)
        self.assertTrue(res_empty['success'])
        self.assertEqual(res_empty['total_count'], 0)
        self.assertEqual(res_empty['total_pages'], 1)
        self.database.reconcile_item_listing.assert_called_once()
        self.assertEqual(self.database.reconcile_item_listing.call_args.args[1], set())

    async def test_placeholder_zero_on_later_page_preserves_positive_total_shortfall_check_and_rejects_bool(self):
        self.enterContext(mock.patch('utils.item_sync.asyncio.sleep', new=mock.AsyncMock()))
        self.enterContext(mock.patch.object(logger, '_log'))
        self.runtime.save_items_list_to_db.side_effect = lambda items, **kwargs: len(items)
        self.database.mark_items_listed.side_effect = lambda cid, ids: len(list(ids))

        # 布尔值 totalCount 仍被拒绝
        for bad_total in (True, False):
            self.response.json.side_effect = None
            self.response.json.return_value = {
                'ret': ['SUCCESS::调用成功'],
                'data': {'cardList': [], 'nextPage': False, 'totalCount': bad_total},
            }
            bad_res = await self.runtime.get_item_list_info(1, 20)
            self.assertFalse(bad_res.get('success', False))

        # 第 1 页返回真实 totalCount=25，第 2 页空且 totalCount=0，仍须捕获少页而不误下架
        page_1_cards = [{'cardData': {'id': f'p1-{i}', 'title': f'p1-{i}'}} for i in range(20)]
        shortfall_round = [
            {'ret': ['SUCCESS::调用成功'], 'data': {'cardList': page_1_cards, 'nextPage': True, 'totalCount': 25}},
            {'ret': ['SUCCESS::调用成功'], 'data': {'cardList': [], 'nextPage': False, 'totalCount': 0}},
        ]
        self.response.json.side_effect = shortfall_round * 3
        res_short = await sync_all_item_pages(self.runtime, self.database, page_size=20)
        self.assertFalse(res_short['success'])
        self.assertIn('总数不一致', res_short['error'])
        self.database.reconcile_item_listing.assert_not_called()


class ItemSyncJobsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.jobs = ItemSyncJobs()
        self.db = mock.Mock()
        self.db.get_cookie_by_id.return_value = {'cookies_str': 'synthetic-cookie'}
        self.user = {'user_id': 1}
        self.executor = mock.AsyncMock(return_value={
            'success': True,
            'complete': True,
            'total_count': 61,
            'total_pages': 4,
            'unlisted_count': 0,
            'detail_total': 61,
            'detail_processed': 61,
            'detail_success': 61,
            'message': '成功同步 61 个商品（共4页），0 个历史商品标记为非在售，详情刷新 61/61',
        })

        def ensure_access(account_id, user):
            normalized = str(account_id).strip()
            if {'a': 1, 'b': 2}.get(normalized) != user['user_id']:
                raise HTTPException(status_code=403, detail='无权访问该账号')
            return normalized

        namespace = {
            'app': self.app, 'Depends': Depends, 'HTTPException': HTTPException,
            'Dict': Dict, 'Any': Any, 'get_current_user': lambda: self.user,
            '_ensure_cookie_access': ensure_access, 'db_manager': self.db,
            'item_sync_jobs': self.jobs, 'logger': mock.Mock(),
        }
        source = Path(__file__).resolve().parents[1] / 'reply_server.py'
        tree = ast.parse(source.read_text())
        names = {'_execute_item_sync_all', 'get_all_items_from_account', 'get_item_sync_job'}
        nodes = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), namespace)
        self.execute_real = namespace['_execute_item_sync_all']
        namespace['_execute_item_sync_all'] = self.executor
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://sync.test')

    async def asyncTearDown(self):
        tasks = list(self.jobs.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.aclose()

    async def test_background_sync_returns_immediately_reuses_job_and_reports_progress(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def execute(account_id, cookies, progress):
            await progress({
                'stage': 'details',
                'list_complete': True,
                'total_pages': 4,
                'total_count': 61,
                'detail_total': 61,
                'detail_processed': 10,
                'detail_success': 10,
                'message': '商品列表已完整同步（共 61 件），正在刷新详情 10/61…',
            })
            entered.set()
            await release.wait()
            return {
                'success': True, 'complete': True, 'total_pages': 4, 'total_count': 61,
                'unlisted_count': 0, 'detail_total': 61, 'detail_processed': 61, 'detail_success': 61,
                'message': '成功同步 61 个商品（共4页），详情刷新 61/61',
            }

        self.executor.side_effect = execute
        first = await asyncio.wait_for(
            self.client.post('/items/get-all-from-account', json={'cookie_id': 'a', 'background': True}),
            1,
        )
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['accepted'])
        job_id = first.json()['job']['job_id']
        task = self.jobs.tasks[job_id]
        await asyncio.wait_for(entered.wait(), 1)

        mid = (await self.client.get(f'/items/sync-jobs/a/{job_id}')).json()['job']
        self.assertTrue(mid['list_complete'])
        self.assertEqual(mid['total_count'], 61)
        self.assertEqual(mid['detail_processed'], 10)

        # 连续点击同一账号应复用现有任务，不重复执行。
        second = await self.client.post('/items/get-all-from-account?background=true', json={'cookie_id': 'a'})
        self.assertEqual(second.json()['job']['job_id'], job_id)
        self.executor.assert_awaited_once()

        release.set()
        await task
        finished = (await self.client.get(f'/items/sync-jobs/a/{job_id}')).json()['job']
        self.assertEqual(finished['status'], 'completed')
        self.assertEqual(finished['total_count'], 61)
        self.assertEqual(finished['detail_success'], 61)

    async def test_job_status_enforces_user_and_account_ownership(self):
        job = self.jobs.start('a', 1, mock.AsyncMock(return_value={'success': True, 'complete': True}))
        job_id = job['job_id']
        self.user = {'user_id': 2}
        self.assertEqual((await self.client.get(f'/items/sync-jobs/a/{job_id}')).status_code, 403)
        self.assertEqual((await self.client.get(f'/items/sync-jobs/b/{job_id}')).status_code, 403)
        self.assertEqual(
            (await self.client.post('/items/get-all-from-account', json={'cookie_id': 'a', 'background': True})).status_code,
            403,
        )
        self.user = {'user_id': 1}
        self.assertEqual((await self.client.get('/items/sync-jobs/a/missing')).status_code, 404)

    async def test_legacy_post_remains_synchronous_and_executor_closes_session(self):
        resp = await self.client.post('/items/get-all-from-account', json={'cookie_id': 'a'})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('accepted', resp.json())
        self.assertEqual(resp.json()['total_count'], 61)
        self.executor.assert_awaited_once_with('a', 'synthetic-cookie')

        runtime = SimpleNamespace(
            get_all_items=mock.AsyncMock(side_effect=asyncio.CancelledError()),
            close_session=mock.AsyncMock(),
        )
        module = ModuleType('XianyuAutoAsync')
        module.XianyuLive = mock.Mock(return_value=runtime)
        with mock.patch.dict(sys.modules, {'XianyuAutoAsync': module}):
            with self.assertRaises(asyncio.CancelledError):
                await self.execute_real('a', 'synthetic-cookie')
        runtime.close_session.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
