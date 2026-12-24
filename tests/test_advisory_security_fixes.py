"""GHSA-35rg-q2qg-3r77 安全修复回归测试。

覆盖：
1. 前端 XSS 修复（escapeHtml 唯一且转义 5 字符、URL 协议白名单、聊天卡片无内联 onclick、删除预览与 AI 测试回复无未转义 innerHTML）
2. POST /xianyu/reply 鉴权（内部令牌 / 本人登录态校验，防跨用户越权）
3. USER_REGISTRATION_ENABLED=false 与 SHOW_DEFAULT_LOGIN_INFO=false 环境变量生效与锁定
4. GET/PUT /cards 敏感请求头与 yifan_api.user_key 脱敏及编辑回填
5. 热更新 Docker 默认禁用、管理员统一鉴权、路径穿越与 SHA-256/MD5 严格完整性校验
6. 遗留第三方硬编码明文 HTTP 地址清理与容器权限收紧
"""

import asyncio
from contextlib import ExitStack, chdir
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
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


class _FakeAiohttpResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAiohttpSession:
    def __init__(self, status: int, body: bytes):
        self._response = _FakeAiohttpResponse(status, body)

    def get(self, url, timeout=None):
        return self._response


class AdvisorySecurityFixesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = cls.repo_root / '.agent-cache' / 'test'
        cache_tmp.mkdir(parents=True, exist_ok=True)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory(dir=str(cache_tmp)))
        cls.resources.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'advisory-security.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'SQL_LOG_ENABLED': 'false',
            'USER_REGISTRATION_ENABLED': '',
            'FORCE_DISABLE_REGISTRATION': '',
            'SHOW_DEFAULT_LOGIN_INFO': '',
            'DOCKER_ENV': '',
            'ALLOW_DOCKER_HOT_UPDATE': '',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        cls.resources.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.resources.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        cls.db_module = importlib.import_module('db_manager')
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'case-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.admin_user = self.db.get_user_by_username('admin')
        self.assertIsNotNone(self.admin_user)
        self.assertTrue(self.db.create_user('alice_sec', 'alice_sec@example.invalid', 'AlicePass123!'))
        self.assertTrue(self.db.create_user('bob_sec', 'bob_sec@example.invalid', 'BobPass123!'))
        self.alice = self.db.get_user_by_username('alice_sec')
        self.bob = self.db.get_user_by_username('bob_sec')

        self.admin_token = secrets.token_urlsafe(32)
        self.alice_token = secrets.token_urlsafe(32)
        self.bob_token = secrets.token_urlsafe(32)
        sessions = {
            self.admin_token: {
                'user_id': self.admin_user['id'],
                'username': self.admin_user['username'],
                'is_admin': True,
                'timestamp': time.time(),
            },
            self.alice_token: {
                'user_id': self.alice['id'],
                'username': self.alice['username'],
                'is_admin': False,
                'timestamp': time.time(),
            },
            self.bob_token: {
                'user_id': self.bob['id'],
                'username': self.bob['username'],
                'is_admin': False,
                'timestamp': time.time(),
            },
        }
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', sessions))

        self.db.save_cookie('alice_cookie_1', 'unb=111; _m_h5_tk=aaa', user_id=self.alice['id'])
        self.db.save_cookie('bob_cookie_1', 'unb=222; _m_h5_tk=bbb', user_id=self.bob['id'])
        self.db.save_default_reply('alice_cookie_1', True, '你好 {send_user_name}', reply_once=False)
        self.db.save_default_reply('bob_cookie_1', True, 'Bob默认回复', reply_once=False)
        self.db.set_system_setting('registration_enabled', 'true')
        self.db.set_system_setting('show_default_login_info', 'true')

    def _auth_headers(self, token: str) -> dict:
        return {'Authorization': f'Bearer {token}'}

    # ---------- 1. 前端 XSS 修复 ----------

    def test_frontend_xss_helpers_and_sinks(self):
        app_js = (self.repo_root / 'static' / 'js' / 'app.js').read_text(encoding='utf-8')

        # 唯一 escapeHtml 实现
        self.assertEqual(len(re.findall(r'function\s+escapeHtml\s*\(', app_js)), 1)

        # 不再存在危险的内联 window.open 字符串拼接与未转义 innerHTML 写入
        self.assertNotIn("onclick=\"window.open('", app_js)
        self.assertNotIn("onclick=\"window.open(this.src", app_js)
        self.assertNotIn("div.innerHTML = `<strong>${key}:</strong> ${record[key] || '-'}`;", app_js)
        self.assertNotIn("testReplyContent.innerHTML = result.reply;", app_js)
        self.assertNotIn("onclick=\"deleteItem('${escapeHtml", app_js)
        self.assertNotIn("onclick=\"deleteItemReply('${escapeHtml", app_js)
        self.assertNotIn("onclick=\"editCommentTemplate(${template.id}, '${escapeHtml", app_js)

        # 用 Node.js 实测 escapeHtml、sanitizeExternalUrl 与 renderChatMessages 真实逻辑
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

const sandbox = {
  window: { location: { origin: 'https://panel.example.test' } },
  URL,
};
vm.createContext(sandbox);
vm.runInContext(
  extractFn('escapeHtml') + '\n' +
  extractFn('sanitizeExternalUrl') + '\n' +
  extractFn('renderChatMessages'),
  sandbox
);

const escaped = sandbox.escapeHtml(`&<>"'`);
if (escaped !== '&amp;&lt;&gt;&quot;&#39;') {
  throw new Error('escapeHtml mismatch: ' + escaped);
}

const badUrls = [
  'javascript:alert(1)',
  'JaVaScRiPt:alert(document.cookie)',
  'java\nscript:alert(1)',
  'data:text/html,<script>alert(1)</script>',
  'vbscript:msgbox(1)',
  '#',
  '   ',
];
for (const u of badUrls) {
  const out = sandbox.sanitizeExternalUrl(u);
  if (out !== '') throw new Error(`bad URL not blocked: ${u} -> ${out}`);
}

const okHttp = sandbox.sanitizeExternalUrl('https://www.goofish.com/item?id=1');
if (okHttp !== 'https://www.goofish.com/item?id=1') {
  throw new Error('valid https rejected: ' + okHttp);
}
const okRel = sandbox.sanitizeExternalUrl('/static/uploads/images/demo.png');
if (okRel !== 'https://panel.example.test/static/uploads/images/demo.png') {
  throw new Error('valid relative rejected: ' + okRel);
}

const html = sandbox.renderChatMessages([
  {
    created_at: '2026-12-16 12:00:00',
    direction: 2,
    content_type: 3,
    content: '<img src=x onerror=alert(1)>',
    image_url: "https://img.example.test/p.jpg' onclick='alert(1)",
    media_url: 'javascript:alert(localStorage.auth_token)',
  },
  {
    created_at: '2026-12-16 12:01:00',
    direction: 2,
    content_type: 4,
    content: '点这里',
    link_url: 'javascript:alert(2)',
  },
  {
    created_at: '2026-12-16 12:02:00',
    direction: 2,
    content_type: 5,
    content: '商品',
    image_url: 'https://img.example.test/item.png',
    link_url: 'https://www.goofish.com/item?id=99',
  },
]);

if (html.toLowerCase().includes('javascript:')) {
  throw new Error('javascript: leaked into rendered HTML: ' + html);
}
if (/\sonclick\s*=/i.test(html)) {
  throw new Error('inline onclick attribute leaked into rendered HTML: ' + html);
}
if (!html.includes('&#39;%20onclick=&#39;alert(1)')) {
  throw new Error('single quotes in URL were not HTML-escaped: ' + html);
}
if (html.includes('<img src=x onerror=alert(1)>')) {
  throw new Error('unescaped tag leaked into rendered HTML: ' + html);
}
if (!html.includes('data-open-url="https://www.goofish.com/item?id=99"')) {
  throw new Error('expected data-open-url missing: ' + html);
}
console.log('NODE_XSS_CHECK_OK');
"""
        proc = subprocess.run(
            ['node', '-e', node_script, str(self.repo_root / 'static' / 'js' / 'app.js')],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node XSS 检查失败:\nstdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn('NODE_XSS_CHECK_OK', proc.stdout)

    # ---------- 2. POST /xianyu/reply 鉴权 ----------

    def test_xianyu_reply_requires_internal_token_or_cookie_owner(self):
        payload = {
            'cookie_id': 'alice_cookie_1',
            'msg_time': '2026-12-16 12:00:00',
            'user_url': 'https://www.goofish.com/im',
            'send_user_id': 'buyer_1',
            'send_user_name': '买家A',
            'item_id': 'item_1',
            'send_message': '在吗',
            'chat_id': 'chat_sec_1',
        }

        # 未授权拒绝
        resp_unauth = self.client.post('/xianyu/reply', json=payload)
        self.assertEqual(resp_unauth.status_code, 401)

        # 错误内部令牌拒绝
        resp_bad_token = self.client.post(
            '/xianyu/reply',
            json=payload,
            headers={'X-Internal-Reply-Token': 'wrong-token'},
        )
        self.assertEqual(resp_bad_token.status_code, 401)

        # 其他普通用户越权调用 alice 的 cookie_id 被拒
        resp_bob = self.client.post(
            '/xianyu/reply',
            json=payload,
            headers=self._auth_headers(self.bob_token),
        )
        self.assertIn(resp_bob.status_code, {403, 404})

        # 本人登录态放行
        resp_alice = self.client.post(
            '/xianyu/reply',
            json=payload,
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(resp_alice.status_code, 200)
        self.assertEqual(resp_alice.json()['data']['send_msg'], '你好 买家A')

        # 合法进程内令牌放行
        from utils.security_helpers import INTERNAL_REPLY_TOKEN_HEADER, get_internal_reply_token, is_loopback_url

        resp_internal = self.client.post(
            '/xianyu/reply',
            json=payload,
            headers={INTERNAL_REPLY_TOKEN_HEADER: get_internal_reply_token()},
        )
        self.assertEqual(resp_internal.status_code, 200)
        self.assertEqual(resp_internal.json()['data']['send_msg'], '你好 买家A')

        self.assertTrue(is_loopback_url('http://localhost:8090/xianyu/reply'))
        self.assertTrue(is_loopback_url('http://127.0.0.1:8090/xianyu/reply'))
        self.assertFalse(is_loopback_url('https://evil.example.invalid/xianyu/reply'))

    # ---------- 3. USER_REGISTRATION_ENABLED 环境变量生效 ----------

    def test_user_registration_disabled_env_enforced_across_db_and_routes(self):
        # 1) 全新数据库初始化时直接按环境变量写入 false
        fresh_db_path = str(Path(self.temp_dir) / 'fresh-reg-disabled.db')
        with mock.patch.dict(os.environ, {
            'USER_REGISTRATION_ENABLED': 'false',
            'SHOW_DEFAULT_LOGIN_INFO': 'false',
        }, clear=False):
            fresh_db = self.db_module.DBManager(db_path=fresh_db_path)
            try:
                self.assertEqual(fresh_db.get_system_setting('registration_enabled'), 'false')
                self.assertEqual(fresh_db.get_system_setting('show_default_login_info'), 'false')
            finally:
                fresh_db.close()

        # 2) 运行时环境变量强制关闭覆盖数据库中的 true
        self.db.set_system_setting('registration_enabled', 'true')
        self.db.set_system_setting('show_default_login_info', 'true')

        with mock.patch.dict(os.environ, {
            'USER_REGISTRATION_ENABLED': 'false',
            'SHOW_DEFAULT_LOGIN_INFO': 'false',
        }, clear=False):
            status_resp = self.client.get('/registration-status')
            self.assertEqual(status_resp.status_code, 200)
            self.assertFalse(status_resp.json()['enabled'])

            login_info_resp = self.client.get('/login-info-status')
            self.assertEqual(login_info_resp.status_code, 200)
            self.assertFalse(login_info_resp.json()['enabled'])

            page_resp = self.client.get('/register.html')
            self.assertEqual(page_resp.status_code, 403)

            reg_resp = self.client.post('/register', json={
                'username': 'new_user_blocked',
                'email': 'blocked@example.invalid',
                'password': 'Password123!',
                'verification_code': '123456',
            })
            self.assertEqual(reg_resp.status_code, 200)
            self.assertFalse(reg_resp.json()['success'])
            self.assertIn('注册功能已关闭', reg_resp.json()['message'])

            code_resp = self.client.post('/send-verification-code', json={
                'email': 'blocked@example.invalid',
                'type': 'register',
            })
            self.assertEqual(code_resp.status_code, 200)
            self.assertFalse(code_resp.json()['success'])
            self.assertIn('注册功能已关闭', code_resp.json()['message'])

            # 管理员在环境变量锁定关闭时尝试通过接口打开，返回 400
            put_reg = self.client.put(
                '/registration-settings',
                json={'enabled': True},
                headers=self._auth_headers(self.admin_token),
            )
            self.assertEqual(put_reg.status_code, 400)

            put_setting = self.client.put(
                '/system-settings/registration_enabled',
                json={'value': 'true'},
                headers=self._auth_headers(self.admin_token),
            )
            self.assertEqual(put_setting.status_code, 400)

            sys_settings = self.client.get(
                '/system-settings',
                headers=self._auth_headers(self.admin_token),
            )
            self.assertEqual(sys_settings.status_code, 200)
            self.assertEqual(sys_settings.json()['registration_enabled'], 'false')
            self.assertEqual(sys_settings.json()['show_default_login_info'], 'false')

    # ---------- 4. API 卡券敏感头与商户密钥脱敏 + 编辑回填 ----------

    def test_cards_mask_secrets_on_read_and_preserve_on_update(self):
        from utils.security_helpers import CARD_SECRET_MASK

        # 创建 API 卡券（headers 为 JSON 字符串，匹配前端实际存储形态）
        create_api = self.client.post(
            '/cards',
            json={
                'name': '测试API卡券',
                'type': 'api',
                'api_config': {
                    'url': 'https://cards.example.invalid/issue',
                    'method': 'POST',
                    'timeout': 10,
                    'headers': json.dumps({
                        'Authorization': 'Bearer sk-real-secret-token',
                        'X-Api-Key': 'raw-api-key-123',
                        'Cookie': 'session=secret-cookie',
                        'X-Delivery-Token': '{delivery_token}',
                        'Content-Type': 'application/json',
                    }),
                    'params': '{}',
                },
            },
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(create_api.status_code, 200)
        api_card_id = create_api.json()['id']

        # 创建亦凡卡券
        create_yifan = self.client.post(
            '/cards',
            json={
                'name': '测试亦凡卡券',
                'type': 'yifan_api',
                'api_config': {
                    'user_id': '10001',
                    'user_key': 'yifan-super-secret',
                    'goods_id': '20002',
                    'callback_url': 'https://cb.example.invalid/yifan',
                },
            },
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(create_yifan.status_code, 200)
        yifan_card_id = create_yifan.json()['id']

        # GET /cards 与 GET /cards/{id} 不得返回明文凭据
        list_resp = self.client.get('/cards', headers=self._auth_headers(self.alice_token))
        self.assertEqual(list_resp.status_code, 200)
        list_text = list_resp.text
        self.assertNotIn('sk-real-secret-token', list_text)
        self.assertNotIn('raw-api-key-123', list_text)
        self.assertNotIn('session=secret-cookie', list_text)
        self.assertNotIn('yifan-super-secret', list_text)

        detail_resp = self.client.get(f'/cards/{api_card_id}', headers=self._auth_headers(self.alice_token))
        self.assertEqual(detail_resp.status_code, 200)
        detail_card = detail_resp.json()
        masked_headers = json.loads(detail_card['api_config']['headers'])
        self.assertEqual(masked_headers['Authorization'], f'Bearer {CARD_SECRET_MASK}')
        self.assertEqual(masked_headers['X-Api-Key'], CARD_SECRET_MASK)
        self.assertEqual(masked_headers['Cookie'], CARD_SECRET_MASK)
        self.assertEqual(masked_headers['X-Delivery-Token'], '{delivery_token}')
        self.assertEqual(masked_headers['Content-Type'], 'application/json')

        # 编辑卡券其他字段，原样提交脱敏后的 headers，应自动保留数据库里的真实密钥
        update_keep = self.client.put(
            f'/cards/{api_card_id}',
            json={
                'name': '测试API卡券-改名',
                'type': 'api',
                'api_config': detail_card['api_config'],
            },
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(update_keep.status_code, 200)
        stored_after_keep = self.db.get_card_by_id(api_card_id, self.alice['id'])
        stored_headers = json.loads(stored_after_keep['api_config']['headers'])
        self.assertEqual(stored_headers['Authorization'], 'Bearer sk-real-secret-token')
        self.assertEqual(stored_headers['X-Api-Key'], 'raw-api-key-123')
        self.assertEqual(stored_headers['Cookie'], 'session=secret-cookie')

        # 显式修改某个敏感头时，应写入新密钥，未改动的敏感头继续保留原值
        edited_headers = dict(masked_headers)
        edited_headers['X-Api-Key'] = 'rotated-key-456'
        update_rotate = self.client.put(
            f'/cards/{api_card_id}',
            json={
                'name': '测试API卡券-轮换',
                'type': 'api',
                'api_config': {
                    **detail_card['api_config'],
                    'headers': json.dumps(edited_headers),
                },
            },
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(update_rotate.status_code, 200)
        stored_after_rotate = self.db.get_card_by_id(api_card_id, self.alice['id'])
        rotated_headers = json.loads(stored_after_rotate['api_config']['headers'])
        self.assertEqual(rotated_headers['Authorization'], 'Bearer sk-real-secret-token')
        self.assertEqual(rotated_headers['X-Api-Key'], 'rotated-key-456')

        # 亦凡卡券脱敏与回填
        yifan_detail = self.client.get(f'/cards/{yifan_card_id}', headers=self._auth_headers(self.alice_token)).json()
        self.assertEqual(yifan_detail['api_config']['user_key'], CARD_SECRET_MASK)
        update_yifan = self.client.put(
            f'/cards/{yifan_card_id}',
            json={
                'name': '测试亦凡卡券-保留密钥',
                'type': 'yifan_api',
                'api_config': yifan_detail['api_config'],
            },
            headers=self._auth_headers(self.alice_token),
        )
        self.assertEqual(update_yifan.status_code, 200)
        stored_yifan = self.db.get_card_by_id(yifan_card_id, self.alice['id'])
        self.assertEqual(stored_yifan['api_config']['user_key'], 'yifan-super-secret')

    # ---------- 5. 热更新 Docker 门禁、鉴权与严格完整性校验 ----------

    def test_update_endpoints_admin_only_and_docker_gated(self):
        # 普通用户禁止访问所有热更新管理/进度/哈希/重启接口
        for method, path in (
            ('POST', '/api/update/apply'),
            ('POST', '/api/update/restart'),
            ('GET', '/api/update/progress'),
            ('GET', '/api/update/local-hashes'),
            ('POST', '/api/update/cleanup-backups'),
            ('GET', '/api/update/file-changes'),
            ('POST', '/api/update/save-hashes'),
            ('GET', '/api/update/saved-hashes'),
        ):
            with self.subTest(method=method, path=path):
                resp = self.client.request(method, path, headers=self._auth_headers(self.alice_token))
                self.assertEqual(resp.status_code, 403)

        # Docker 环境下默认禁用 /api/update/apply 与 /api/update/restart
        with mock.patch.dict(os.environ, {'DOCKER_ENV': 'true', 'ALLOW_DOCKER_HOT_UPDATE': ''}, clear=False):
            apply_resp = self.client.post('/api/update/apply', headers=self._auth_headers(self.admin_token))
            self.assertEqual(apply_resp.status_code, 403)
            restart_resp = self.client.post('/api/update/restart', headers=self._auth_headers(self.admin_token))
            self.assertEqual(restart_resp.status_code, 403)

        # 显式开启 ALLOW_DOCKER_HOT_UPDATE=true 时放行（mock perform_update 避免真实网络）
        fake_updater = mock.MagicMock()
        fake_updater.perform_update = mock.AsyncMock(return_value={
            'success': True,
            'message': '所有文件已是最新',
            'updated_files': [],
            'deleted_files': [],
            'needs_restart': False,
            'new_version': 'v2.1.1',
        })
        with mock.patch.dict(os.environ, {'DOCKER_ENV': 'true', 'ALLOW_DOCKER_HOT_UPDATE': 'true'}, clear=False), \
             mock.patch.object(self.server, 'get_updater', return_value=fake_updater):
            allowed_resp = self.client.post('/api/update/apply', headers=self._auth_headers(self.admin_token))
            self.assertEqual(allowed_resp.status_code, 200)
            self.assertTrue(allowed_resp.json()['success'])

    def test_auto_updater_enforces_strict_hash_and_path_bounds(self):
        from auto_updater import AutoUpdater, FileUpdate, UpdateManifest
        from generate_update_manifest import generate_manifest

        app_dir = Path(self.temp_dir) / 'updater-app'
        app_dir.mkdir(parents=True, exist_ok=True)
        (app_dir / 'static').mkdir(parents=True, exist_ok=True)
        (app_dir / 'static' / 'version.txt').write_text('v2.1.1\n', encoding='utf-8')
        (app_dir / 'demo.py').write_text('print("ok")\n', encoding='utf-8')

        # manifest 生成同时输出 md5 与 sha256
        manifest_dict = generate_manifest(app_dir, version='v2.1.1')
        demo_entry = next(f for f in manifest_dict['files'] if f['path'] == 'demo.py')
        self.assertEqual(demo_entry['sha256'], hashlib.sha256(b'print("ok")\n').hexdigest())
        self.assertEqual(demo_entry['md5'], hashlib.md5(b'print("ok")\n').hexdigest())

        updater = AutoUpdater(app_dir=str(app_dir), current_version='v2.1.1')

        # 1) get_files_to_update 拒绝越界路径与无哈希条目
        manifest = UpdateManifest(
            version='v2.1.2',
            release_date='2026-12-16',
            description='test',
            files=[
                FileUpdate(
                    path='../escape.py',
                    md5='d41d8cd98f00b204e9800998ecf8427e',
                    sha256=hashlib.sha256(b'').hexdigest(),
                    size=0,
                    download_url='https://example.invalid/escape.py',
                    version='v2.1.2',
                    requires_restart=True,
                ),
                FileUpdate(
                    path='no_hash.py',
                    md5='',
                    sha256='',
                    size=10,
                    download_url='https://example.invalid/no_hash.py',
                    version='v2.1.2',
                    requires_restart=True,
                ),
                FileUpdate(
                    path='valid.py',
                    md5=hashlib.md5(b'new-content').hexdigest(),
                    sha256=hashlib.sha256(b'new-content').hexdigest(),
                    size=11,
                    download_url='https://example.invalid/valid.py',
                    version='v2.1.2',
                    requires_restart=True,
                ),
            ],
        )
        pending = asyncio.run(updater.get_files_to_update(manifest))
        self.assertEqual([item.path for item in pending], ['valid.py'])

        # 2) download_file 拒绝缺少哈希
        no_hash_item = FileUpdate(
            path='static/version.txt',
            md5='',
            sha256='',
            size=6,
            download_url='https://example.invalid/version.txt',
            version='v2.1.2',
            requires_restart=False,
        )
        self.assertIsNone(asyncio.run(updater.download_file(no_hash_item, _FakeAiohttpSession(200, b'v2.1.2'))))

        # 3) download_file 不再豁免 version.txt 的哈希不匹配
        bad_version_item = FileUpdate(
            path='static/version.txt',
            md5=hashlib.md5(b'expected').hexdigest(),
            sha256='',
            size=8,
            download_url='https://example.invalid/version.txt',
            version='v2.1.2',
            requires_restart=False,
        )
        self.assertIsNone(asyncio.run(updater.download_file(bad_version_item, _FakeAiohttpSession(200, b'tampered'))))

        # 4) SHA-256 不匹配拒绝；SHA-256 与 MD5 均匹配时通过
        good_payload = b'print("verified")\n'
        bad_sha_item = FileUpdate(
            path='demo.py',
            md5=hashlib.md5(good_payload).hexdigest(),
            sha256='0' * 64,
            size=len(good_payload),
            download_url='https://example.invalid/demo.py',
            version='v2.1.2',
            requires_restart=True,
        )
        self.assertIsNone(asyncio.run(updater.download_file(bad_sha_item, _FakeAiohttpSession(200, good_payload))))

        good_item = FileUpdate(
            path='demo.py',
            md5=hashlib.md5(good_payload).hexdigest(),
            sha256=hashlib.sha256(good_payload).hexdigest(),
            size=len(good_payload),
            download_url='https://example.invalid/demo.py',
            version='v2.1.2',
            requires_restart=True,
        )
        self.assertEqual(
            asyncio.run(updater.download_file(good_item, _FakeAiohttpSession(200, good_payload))),
            good_payload,
        )

    # ---------- 6. 遗留硬编码第三方明文 HTTP 地址清理 & 容器权限 ----------

    def test_legacy_third_party_urls_and_docker_777_removed(self):
        legacy_markers = (
            '36.111.68.231',
            '116.196.116.76',
            'price.78shuk.top',
            'selfapi.zhinianboke.com',
        )
        for relpath in ('XianyuAutoAsync.py', 'config.py', 'global_config.yml'):
            content = (self.repo_root / relpath).read_text(encoding='utf-8')
            for marker in legacy_markers:
                self.assertNotIn(marker, content, f'{relpath} 仍残留硬编码第三方地址: {marker}')

        for dockerfile in ('Dockerfile', 'Dockerfile-cn'):
            df_content = (self.repo_root / dockerfile).read_text(encoding='utf-8')
            self.assertNotIn('chmod 777', df_content, f'{dockerfile} 不应继续使用 chmod 777')
            self.assertIn('chmod 750', df_content)

        # 运行期验证：未配置 qq_notification_api_url 或 yifan 下单地址时，不发起外发请求
        from XianyuAutoAsync import XianyuLive

        live = XianyuLive.__new__(XianyuLive)
        live._sanitize_api_url_for_log = XianyuLive._sanitize_api_url_for_log
        live._safe_str = lambda err: str(err)

        self.db.set_system_setting('qq_notification_api_url', '')
        with mock.patch.dict(os.environ, {'QQ_NOTIFICATION_API_URL': ''}, clear=False), \
             mock.patch('aiohttp.ClientSession') as session_cls:
            qq_ok = asyncio.run(live._send_qq_notification({'qq_number': '123456'}, 'hello'))
            self.assertFalse(qq_ok)
            session_cls.assert_not_called()

        with mock.patch('aiohttp.ClientSession') as session_cls:
            yifan_res = asyncio.run(live._get_yifan_api_card_content({
                'id': 1,
                'card_name': 'test',
                'api_config': {'user_id': 'u1', 'user_key': 'k1', 'goods_id': 'g1'},
            }))
            self.assertIsNone(yifan_res)
            yifan_acc_res = asyncio.run(live._call_yifan_api_with_account(
                {'id': 1, 'card_name': 'test', 'api_config': {'user_id': 'u1', 'user_key': 'k1', 'goods_id': 'g1'}},
                'acc123',
            ))
            self.assertIsNone(yifan_acc_res)
            session_cls.assert_not_called()

    def test_login_page_injects_initial_config_and_hides_disabled_sections_by_default(self):
        self.db.set_system_setting('login_captcha_enabled', 'false')
        self.db.set_system_setting('show_default_login_info', 'false')
        self.db.set_system_setting('registration_enabled', 'false')

        for path in ('/', '/login.html'):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertIn('no-store', resp.headers.get('cache-control', ''))
            self.assertIn(
                'window.__LOGIN_CONFIG__ = {"loginCaptchaEnabled": false, "showDefaultLoginInfo": false, "registrationEnabled": false};',
                resp.text,
            )
            self.assertNotIn('<!-- __LOGIN_CONFIG_SCRIPT__ -->', resp.text)
            self.assertIn('#defaultLoginInfo {\n      display: none;', resp.text)

        self.db.set_system_setting('login_captcha_enabled', 'true')
        self.db.set_system_setting('show_default_login_info', 'true')
        self.db.set_system_setting('registration_enabled', 'true')
        with mock.patch.dict(os.environ, {
            'USER_REGISTRATION_ENABLED': 'true',
            'SHOW_DEFAULT_LOGIN_INFO': 'true',
        }, clear=False):
            resp_enabled = self.client.get('/login.html')
            self.assertEqual(resp_enabled.status_code, 200)
            self.assertIn(
                'window.__LOGIN_CONFIG__ = {"loginCaptchaEnabled": true, "showDefaultLoginInfo": true, "registrationEnabled": true};',
                resp_enabled.text,
            )


if __name__ == '__main__':
    unittest.main()
