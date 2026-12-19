import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

with mock.patch("utils.node_runtime.configure_playwright_node"), \
     mock.patch("file_log_collector.setup_file_logging"):
    import reply_server
from utils.time_utils import parse_db_timestamp


class LatestRiskLogEpochUtcTest(unittest.TestCase):
    """风控日志时间戳必须按 UTC 解析，避免 Asia/Shanghai 部署 8 小时偏差。"""

    def test_utc_string_parsed_without_local_timezone_drift(self):
        # SQLite CURRENT_TIMESTAMP 写入的是 UTC 无时区字符串
        utc_str = "2026-07-13 09:52:05"
        expected = parse_db_timestamp(utc_str).timestamp()

        with mock.patch.object(
            reply_server.db_manager,
            "get_risk_control_logs",
            return_value=[{"updated_at": utc_str}],
        ):
            epoch = reply_server._get_latest_risk_log_epoch_for_account("acc")

        self.assertIsNotNone(epoch)
        self.assertAlmostEqual(epoch, expected, delta=0.001)
        # 对照"错误地按本地时区解析同一字符串"：东八区下同一时钟串按本地解释得到的
        # 绝对时刻比按 UTC 解释早 8 小时，故正确(UTC)结果应比它大 28800 秒。
        naive_local = __import__("datetime").datetime.strptime(
            utc_str, "%Y-%m-%d %H:%M:%S"
        ).timestamp()
        if naive_local != expected:  # 仅当运行环境本地时区非 UTC 时才有区分度
            self.assertAlmostEqual(expected - naive_local, 8 * 3600, delta=1)

    def test_picks_latest_among_multiple_and_skips_unparseable(self):
        with mock.patch.object(
            reply_server.db_manager,
            "get_risk_control_logs",
            return_value=[
                {"updated_at": "2026-07-13 10:00:00"},
                {"updated_at": ""},                    # 空 -> 跳过
                {"updated_at": "not-a-date"},          # 非法 -> 跳过
                {"created_at": "2026-07-13 11:30:00"}, # 回退 created_at
            ],
        ):
            epoch = reply_server._get_latest_risk_log_epoch_for_account("acc")
        self.assertAlmostEqual(
            epoch, parse_db_timestamp("2026-07-13 11:30:00").timestamp(), delta=0.001
        )

    def test_returns_none_when_no_logs(self):
        with mock.patch.object(
            reply_server.db_manager, "get_risk_control_logs", return_value=[]
        ):
            self.assertIsNone(reply_server._get_latest_risk_log_epoch_for_account("acc"))


class ScreenshotFreshnessTest(unittest.TestCase):
    """截图新鲜度纯函数：60 秒边界 + mtime 读取失败。"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
        self.tmp.write(b"x")
        self.tmp.close()
        self.path = self.tmp.name
        self.mtime = os.path.getmtime(self.path)

    def tearDown(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_no_risk_log_keeps_screenshot(self):
        self.assertEqual(
            reply_server._evaluate_screenshot_freshness(self.path, None),
            ("ok", None),
        )

    def test_boundary_just_within_gap_is_ok(self):
        # 风控恰好比截图晚 60 秒：不超过阈值，仍视为有效
        status, _ = reply_server._evaluate_screenshot_freshness(
            self.path, self.mtime + reply_server._SCREENSHOT_STALE_GAP_SECONDS
        )
        self.assertEqual(status, "ok")

    def test_boundary_just_over_gap_is_stale(self):
        # 超过 60 秒阈值 1 秒：判定过期
        status, message = reply_server._evaluate_screenshot_freshness(
            self.path, self.mtime + reply_server._SCREENSHOT_STALE_GAP_SECONDS + 1
        )
        self.assertEqual(status, "stale")
        self.assertTrue(message)

    def test_older_risk_keeps_screenshot(self):
        status, _ = reply_server._evaluate_screenshot_freshness(
            self.path, self.mtime - 3600
        )
        self.assertEqual(status, "ok")

    def test_deleted_file_race_reports_unavailable_not_stale(self):
        # 文件在选中后被并发删除：必须报"不可用"，不能因 mtime=0 误判为"过期"
        os.unlink(self.path)
        status, message = reply_server._evaluate_screenshot_freshness(
            self.path, self.mtime + 10 * 3600  # 即便风控远晚于截图，也不应报 stale
        )
        self.assertEqual(status, "unavailable")
        self.assertTrue(message)


class FaceVerificationScreenshotApiAndPollingTest(unittest.TestCase):
    """PR #171 回归测试：过期截图附 stale 返回、活跃会话附 session_id、管理员轮询对齐与前端清理/XSS。"""

    def setUp(self):
        cache_dir = Path(PROJECT_ROOT) / ".agent-cache" / "test"
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = tempfile.TemporaryDirectory(dir=str(cache_dir))
        self.addCleanup(self.tmp_dir.cleanup)

        self.uploads_dir = Path(self.tmp_dir.name) / "uploads" / "images"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)

        self.client = TestClient(reply_server.app)
        self.addCleanup(self.client.close)

        now = time.time()
        self.admin_token = "tok-admin-171"
        self.owner_token = "tok-owner-171"
        self.other_token = "tok-other-171"
        self.sessions = {
            self.admin_token: {"user_id": 1, "username": "admin", "is_admin": True, "timestamp": now},
            self.owner_token: {"user_id": 2, "username": "seller_a", "is_admin": False, "timestamp": now},
            self.other_token: {"user_id": 3, "username": "seller_b", "is_admin": False, "timestamp": now},
        }

    def _bearer(self, token: str):
        return {"Authorization": f"Bearer {token}"}

    def test_stale_screenshot_still_returned_with_stale_flag(self):
        shot_path = self.uploads_dir / "face_verify_acc_stale_1.jpg"
        shot_path.write_bytes(b"fake-jpg")
        mtime = os.path.getmtime(shot_path)

        with mock.patch.object(reply_server, "SESSION_TOKENS", self.sessions), \
             mock.patch.object(reply_server, "static_dir", self.tmp_dir.name), \
             mock.patch.object(reply_server, "password_login_sessions", {}), \
             mock.patch.object(reply_server.db_manager, "get_cookie_details", return_value={"id": "acc_stale", "user_id": 2}), \
             mock.patch.object(reply_server, "_get_latest_verification_risk_log_for_account", return_value=None), \
             mock.patch.object(reply_server, "_get_latest_risk_log_epoch_for_account", return_value=mtime + 300):
            resp = self.client.get("/face-verification/screenshot/acc_stale", headers=self._bearer(self.owner_token))
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            self.assertTrue(data["success"])
            self.assertTrue(data["stale"])
            self.assertTrue(data["stale_message"])
            self.assertTrue(data["screenshot"]["stale"])
            self.assertNotIn("session_id", data)

    def test_active_session_returns_session_id_without_mutating_store_and_admin_can_poll(self):
        shot_path = self.uploads_dir / "face_verify_acc_live_1.png"
        shot_path.write_bytes(b"fake-png")
        stored_session = {
            "account_id": "acc_live",
            "user_id": 2,
            "status": "verification_required",
            "screenshot_path": str(shot_path),
            "timestamp": time.time(),
        }
        login_sessions = {"sess-live-171": stored_session}

        with mock.patch.object(reply_server, "SESSION_TOKENS", self.sessions), \
             mock.patch.object(reply_server, "password_login_sessions", login_sessions), \
             mock.patch.object(reply_server.db_manager, "get_cookie_details", return_value={"id": "acc_live", "user_id": 2}):
            # 1) 管理员查他人账号截图也能拿到 session_id，且不原地修改全局字典
            resp = self.client.get("/face-verification/screenshot/acc_live", headers=self._bearer(self.admin_token))
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            self.assertTrue(data["success"])
            self.assertEqual(data.get("session_id"), "sess-live-171")
            self.assertNotIn("session_id", stored_session)

            # 2) 本人与管理员均能轮询进度，其他普通用户被拒绝
            r_owner = self.client.get("/password-login/check/sess-live-171", headers=self._bearer(self.owner_token))
            self.assertEqual(r_owner.json()["status"], "verification_required")
            r_admin = self.client.get("/password-login/check/sess-live-171", headers=self._bearer(self.admin_token))
            self.assertEqual(r_admin.json()["status"], "verification_required")
            r_other = self.client.get("/password-login/check/sess-live-171", headers=self._bearer(self.other_token))
            self.assertEqual(r_other.json()["status"], "forbidden")

    def test_frontend_verification_polling_lifecycle_and_xss(self):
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

let clearedIntervals = [];
let nextTimerId = 1;
let closedModalCount = 0;
let loadedCookiesCount = 0;
let toasts = [];
let statusEl = { innerHTML: '' };
let hiddenListener = null;
let fetchResponses = [];

const sandbox = {
  encodeURIComponent,
  apiBase: '',
  authToken: 'tok',
  passwordLoginQRModalEventsBound: false,
  passwordLoginQRModalState: { systemClosing: false, cancelInFlight: false },
  passwordLoginPollingState: { sessionId: null, completed: true, inFlight: false },
  refreshCookiePollingState: { sessionId: null, completed: true, inFlight: false },
  manualCookieImportPollingState: { sessionId: null, completed: true, inFlight: false },
  document: {
    getElementById(id) {
      if (id === 'passwordLoginQRStatusText') return statusEl;
      return null;
    },
  },
  setInterval(fn, ms) { return nextTimerId++; },
  clearInterval(id) { clearedIntervals.push(id); },
  closePasswordLoginQRModal() { closedModalCount++; },
  loadCookies() { loadedCookiesCount++; },
  showToast(msg, level) { toasts.push({ msg, level }); },
  async fetch(url) {
    const next = fetchResponses.shift();
    return {
      ok: next.ok !== false,
      status: next.status || 200,
      async json() { return next.body; },
    };
  },
};
vm.createContext(sandbox);
vm.runInContext(
  extractFn('escapeHtml') + '\n' +
  extractFn('bindPasswordLoginQRModalEvents') + '\n' +
  extractFn('buildAccountFaceVerificationInitialStatusHtml') + '\n' +
  extractFn('buildAccountVerificationStatusHtml') + '\n' +
  'var accountVerificationPollingSeq = 0;\n' +
  'var accountVerificationPollingState = { inFlight: false, completed: true, interval: null, token: 0 };\n' +
  extractFn('stopAccountVerificationPolling') + '\n' +
  'async ' + extractFn('startAccountVerificationPolling'),
  sandbox
);

// 1) XSS 转义与创建时间保留
const staleHtml = sandbox.buildAccountFaceVerificationInitialStatusHtml(
  { created_time_str: '2026-12-19 <script>alert(1)</script>' },
  true,
  '<img src=x onerror=alert(2)>'
);
if (staleHtml.includes('<script>') || staleHtml.includes('<img')) {
  throw new Error('XSS leaked in initial status: ' + staleHtml);
}
const progressHtml = sandbox.buildAccountVerificationStatusHtml(
  'verification_required',
  '',
  '2026-12-19 10:00:00'
);
if (!progressHtml.includes('2026-12-19 10:00:00')) {
  throw new Error('created time lost during polling: ' + progressHtml);
}
const failHtml = sandbox.buildAccountVerificationStatusHtml('failed', '<img src=x onerror=1>', '10:00');
if (failHtml.includes('<img')) {
  throw new Error('XSS leaked in failed status: ' + failHtml);
}

(async () => {
  // 2) hidden.bs.modal 必须停掉正在进行的验证轮询
  const fakeModal = {
    addEventListener(evt, fn) { if (evt === 'hidden.bs.modal') hiddenListener = fn; },
  };
  sandbox.bindPasswordLoginQRModalEvents(fakeModal);
  fetchResponses.push({ body: { status: 'verification_required' } });
  await sandbox.startAccountVerificationPolling('sess-1', '10:00');
  await new Promise(r => setImmediate(r));
  if (sandbox.accountVerificationPollingState.completed) {
    throw new Error('polling should remain active on verification_required');
  }
  hiddenListener();
  if (!sandbox.accountVerificationPollingState.completed || clearedIntervals.length === 0) {
    throw new Error('hidden.bs.modal did not stop account verification polling');
  }

  // 3) forbidden 响应应立刻停止轮询，不空转
  fetchResponses.push({ body: { status: 'forbidden', message: '无权限' } });
  await sandbox.startAccountVerificationPolling('sess-2', '10:00');
  await new Promise(r => setImmediate(r));
  if (!sandbox.accountVerificationPollingState.completed) {
    throw new Error('forbidden should stop polling immediately');
  }

  // 4) success 响应应停轮询 + 调 closePasswordLoginQRModal + loadCookies
  fetchResponses.push({ body: { status: 'success' } });
  await sandbox.startAccountVerificationPolling('sess-3', '10:00');
  await new Promise(r => setImmediate(r));
  if (!sandbox.accountVerificationPollingState.completed || closedModalCount !== 1 || loadedCookiesCount !== 1) {
    throw new Error(`success flow mismatch: closed=${closedModalCount}, loaded=${loadedCookiesCount}`);
  }
  console.log('VERIFY_POLLING_FRONTEND_OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(Path(PROJECT_ROOT) / "static" / "js" / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("VERIFY_POLLING_FRONTEND_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
