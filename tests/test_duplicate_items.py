"""PR #174 回归测试：在售商品查重接口（all / same_account / 租户隔离 / 路由优先）与前端筛选/转义辅助函数。"""

from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class DuplicateItemsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_dir = cls.repo_root / '.agent-cache' / 'test'
        cache_dir.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.stack.enter_context(tempfile.TemporaryDirectory(dir=str(cache_dir)))

        cls.stack.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.stack.enter_context(chdir(cls.temp_dir))
        cls.stack.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'init-pr174.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'SQL_LOG_ENABLED': 'false',
        }, clear=False))
        cls.stack.enter_context(mock.patch.object(logger, '_log'))
        cls.stack.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.stack.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'pr174-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.db.create_user('luna_user', 'luna@example.invalid', 'LunaPass123!')
        self.db.create_user('other_seller', 'other@example.invalid', 'OtherPass123!')
        self.luna = self.db.get_user_by_username('luna_user')
        self.other = self.db.get_user_by_username('other_seller')

        self.luna_session = 'sess-luna-174'
        self.other_session = 'sess-other-174'
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            self.luna_session: {
                'user_id': self.luna['id'],
                'username': 'luna_user',
                'is_admin': False,
                'timestamp': time.time(),
            },
            self.other_session: {
                'user_id': self.other['id'],
                'username': 'other_seller',
                'is_admin': False,
                'timestamp': time.time(),
            },
        }))

        self.db.save_cookie('luna_acc_1', 'unb=2001; _m_h5_tk=luna_secret1', user_id=self.luna['id'])
        self.db.save_cookie('luna_acc_2', 'unb=2002; _m_h5_tk=luna_secret2', user_id=self.luna['id'])
        self.db.save_cookie('other_acc_1', 'unb=3001; _m_h5_tk=other_secret1', user_id=self.other['id'])

    def _bearer(self, token: str) -> dict:
        return {'Authorization': f'Bearer {token}'}

    def _insert_item(self, cookie_id: str, item_id: str, title: str, is_listed: int = 1):
        with self.db.lock:
            self.db.conn.execute(
                """
                INSERT OR REPLACE INTO item_info (cookie_id, item_id, item_title, is_listed)
                VALUES (?, ?, ?, ?)
                """,
                (cookie_id, item_id, title, is_listed),
            )
            self.db.conn.commit()

    def test_duplicate_items_scopes_listed_only_tenant_isolation_and_route_precedence(self):
        """验证 all / same_account 口径、仅统计在售、多租户隔离、非法 scope 400 与路由不被 /items/{cid} 拦截。"""
        # 跨账号同名（acc1 x1 + acc2 x1）
        self._insert_item('luna_acc_1', '101', '同名跨号商品', is_listed=1)
        self._insert_item('luna_acc_2', '102', ' 同名跨号商品 ', is_listed=1)
        # 同账号重复 + 另一账号也有 1 件（acc1 x2 + acc2 x1）
        self._insert_item('luna_acc_1', '201', '单号双发商品', is_listed=1)
        self._insert_item('luna_acc_1', '202', '单号双发商品', is_listed=1)
        self._insert_item('luna_acc_2', '203', '单号双发商品', is_listed=1)
        # 一件在售 + 一件非在售：不应视为重复
        self._insert_item('luna_acc_1', '301', '已下架同名', is_listed=1)
        self._insert_item('luna_acc_1', '302', '已下架同名', is_listed=0)
        # 空白标题：应忽略
        self._insert_item('luna_acc_1', '401', '   ', is_listed=1)
        self._insert_item('luna_acc_1', '402', '', is_listed=1)
        # 其他租户的商品：绝不能泄漏给 luna
        self._insert_item('other_acc_1', '901', '同名跨号商品', is_listed=1)
        self._insert_item('other_acc_1', '902', '他户重复商品', is_listed=1)
        self._insert_item('other_acc_1', '903', '他户重复商品', is_listed=1)

        # 刻意让 cookie_manager.manager 为 None：若路由被 /items/{cid} 拦截会返回 500
        with mock.patch.object(self.server.cookie_manager, 'manager', None):
            resp_all = self.client.get('/items/duplicates?scope=all', headers=self._bearer(self.luna_session))
            self.assertEqual(resp_all.status_code, 200, resp_all.text)
            data_all = resp_all.json()
            self.assertEqual(data_all['total'], 2)
            self.assertEqual([d['item_title'] for d in data_all['duplicates']], ['单号双发商品', '同名跨号商品'])
            self.assertEqual(data_all['duplicates'][0]['count'], 3)
            self.assertEqual(data_all['duplicates'][0]['accounts'], {'luna_acc_1': 2, 'luna_acc_2': 1})
            self.assertEqual(data_all['duplicates'][1]['count'], 2)
            self.assertEqual(data_all['duplicates'][1]['accounts'], {'luna_acc_1': 1, 'luna_acc_2': 1})
            self.assertNotIn('901', resp_all.text)
            self.assertNotIn('他户重复商品', resp_all.text)

            resp_same = self.client.get('/items/duplicates?scope=same_account', headers=self._bearer(self.luna_session))
            self.assertEqual(resp_same.status_code, 200, resp_same.text)
            data_same = resp_same.json()
            self.assertEqual(data_same['total'], 1)
            self.assertEqual(data_same['duplicates'][0]['item_title'], '单号双发商品')
            self.assertEqual(data_same['duplicates'][0]['count'], 2)
            self.assertEqual(data_same['duplicates'][0]['accounts'], {'luna_acc_1': 2})
            self.assertEqual(
                sorted(it['item_id'] for it in data_same['duplicates'][0]['items']),
                ['201', '202'],
            )

            resp_bad = self.client.get('/items/duplicates?scope=invalid_value', headers=self._bearer(self.luna_session))
            self.assertEqual(resp_bad.status_code, 400)

    def test_frontend_duplicate_items_filter_and_xss(self):
        """前端筛选口径（跨账号 vs 同账号）与 HTML/链接转义验证。"""
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`missing function ${name}`);
  let i = src.indexOf('{', start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`unterminated function ${name}`);
}

const sandbox = { encodeURIComponent };
vm.createContext(sandbox);
vm.runInContext(
  extractFn('escapeHtml') + '\n' +
  extractFn('filterDuplicateItemsForDisplay') + '\n' +
  extractFn('buildDuplicateItemLineHtml'),
  sandbox
);

const dups = [
  {
    item_title: '同名跨号商品',
    count: 2,
    accounts: { acc_a: 1, acc_b: 1 },
    items: [
      { cookie_id: 'acc_a', item_id: '101' },
      { cookie_id: 'acc_b', item_id: '102' },
    ],
  },
  {
    item_title: '同号双发商品',
    count: 3,
    accounts: { acc_a: 2, acc_b: 1 },
    items: [
      { cookie_id: 'acc_a', item_id: '201' },
      { cookie_id: 'acc_a', item_id: '202' },
      { cookie_id: 'acc_b', item_id: '203' },
    ],
  },
];

// 1) 未勾选「只看同账号」时选 acc_a：应保留 acc_a 参与的跨账号重复分组，不丢失 acc_b 分布
const allForA = sandbox.filterDuplicateItemsForDisplay(dups, 'acc_a', false);
if (allForA.length !== 2) {
  throw new Error('expected 2 groups in all scope for acc_a, got ' + allForA.length);
}
const crossGroup = allForA.find(g => g.item_title === '同名跨号商品');
if (!crossGroup || crossGroup.count !== 2 || crossGroup.accounts.acc_b !== 1) {
  throw new Error('cross-account group broken: ' + JSON.stringify(crossGroup));
}

// 2) 勾选「只看同账号」时选 acc_a：只保留 acc_a 自己数量 > 1 的组且仅展示 acc_a 的商品
const sameForA = sandbox.filterDuplicateItemsForDisplay(dups, 'acc_a', true);
if (sameForA.length !== 1 || sameForA[0].item_title !== '同号双发商品' || sameForA[0].count !== 2) {
  throw new Error('same_account filter broken: ' + JSON.stringify(sameForA));
}

// 3) 链接安全与 XSS 转义
const lineHtml = sandbox.buildDuplicateItemLineHtml({
  cookie_id: '<img src=x onerror=alert(1)>',
  item_id: '12345" onclick="alert(1)',
});
if (lineHtml.includes('<img') || lineHtml.includes('onclick="alert')) {
  throw new Error('XSS leaked in buildDuplicateItemLineHtml: ' + lineHtml);
}
if (!lineHtml.includes('rel="noopener noreferrer"') || !lineHtml.includes('https://www.goofish.com/item?id=12345%22')) {
  throw new Error('unexpected item link: ' + lineHtml);
}
console.log('DUP_FRONTEND_OK');
"""
        proc = subprocess.run(
            ['node', '-e', node_script, str(self.repo_root / 'static' / 'js' / 'app.js')],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn('DUP_FRONTEND_OK', proc.stdout)


if __name__ == '__main__':
    unittest.main()
