import json
import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils.xianyu_slider_stealth import XianyuSliderStealth


class _FakeElement:
    def __init__(self, *, visible=True, text="", on_click=None, box=None):
        self._visible = visible
        self._text = text
        self._on_click = on_click
        self._box = box or {"x": 120, "y": 240, "width": 60, "height": 32}

    def is_visible(self):
        return self._visible

    def text_content(self):
        return self._text

    def click(self, timeout=None):
        if self._on_click:
            self._on_click()

    def bounding_box(self):
        return dict(self._box)


class _FakeMouse:
    def __init__(self, on_click=None):
        self._on_click = on_click

    def click(self, *_args, **_kwargs):
        if self._on_click:
            self._on_click()


class _FakePage:
    def __init__(self, *, title="", url="", selectors=None):
        self._title = title
        self.url = url
        self.frames = []
        self._selectors = selectors or {}
        self.mouse = _FakeMouse()

    def title(self):
        return self._title

    def query_selector(self, selector):
        return self._selectors.get(selector)

    def wait_for_selector(self, selector, timeout=None):
        return self.query_selector(selector)

    def inner_text(self, selector, timeout=None):
        if selector != "body":
            raise AssertionError(f"unexpected selector: {selector}")
        return ""

    def content(self):
        return ""


class _RecoverablePunishPage(_FakePage):
    def __init__(self):
        super().__init__(
            title="验证码拦截",
            url="https://h5api.m.goofish.com/mtop.taobao.idlemessage.pc.login.token/punish?action=captcha&pureCaptcha=",
        )
        self.activated = False
        self.mouse = _FakeMouse(on_click=self.activate)

    def activate(self):
        self.activated = True

    def inner_text(self, selector, timeout=None):
        if selector != "body":
            raise AssertionError(f"unexpected selector: {selector}")
        if self.activated:
            return "亲，请按住滑块，拖动到最右边"
        return "亲，请拖动下方滑块完成验证\n验证失败，点击框体重试(error:unit1)"

    def content(self):
        return self.inner_text("body")

    def query_selector(self, selector):
        if selector in {".nc-container", "#nocaptcha"}:
            return _FakeElement(on_click=self.activate)
        if self.activated and selector in {"#nc_1_n1z", "#nc_1_n1t"}:
            return _FakeElement()
        return None


class _DelayedPunishSliderPage(_FakePage):
    def __init__(self):
        super().__init__(
            title="楠岃瘉鐮佹嫤鎴?",
            url="https://h5api.m.goofish.com/mtop.taobao.idlemessage.pc.login.token/punish?x5secdata=abc123&x5step=2&action=captcha&pureCaptcha=",
        )
        self.phase = 0
        self.ready_phase = 3

    def advance(self):
        self.phase += 1

    def inner_text(self, selector, timeout=None):
        if selector != "body":
            raise AssertionError(f"unexpected selector: {selector}")
        if self.phase >= self.ready_phase:
            return "浜诧紝璇锋寜浣忔粦鍧楋紝鎷栧姩鍒版渶鍙宠竟"
        return "浜诧紝璇锋嫋鍔ㄤ笅鏂规粦鍧楀畬鎴愰獙璇?"

    def content(self):
        return self.inner_text("body")

    def query_selector(self, selector):
        if selector in {"#nocaptcha", ".nc-container"}:
            return _FakeElement()
        if self.phase >= self.ready_phase and selector in {"#nc_1_n1z", "#nc_1_n1t", ".nc_scale"}:
            return _FakeElement()
        return None


class _FakeVerificationFrame:
    def __init__(self, *, verification_type="qr_verify", verify_url="", screenshot_path=None):
        self.verification_type = verification_type
        self.verify_url = verify_url
        self.screenshot_path = screenshot_path
        self.url = verify_url


class _DetachedPunishFrame:
    def __init__(self):
        self.url = (
            "https://passport.goofish.com/newlogin/login.do/_____tmd_____/punish?"
            "x5step=2&action=captcha&pureCaptcha=true&x5secdata=unit_detached"
        )

    def title(self):
        raise Exception("Frame was detached")

    def inner_text(self, *_args, **_kwargs):
        raise Exception("Frame was detached")

    def content(self):
        raise Exception("Frame was detached")

    def query_selector(self, *_args, **_kwargs):
        raise Exception("Frame was detached")


class SliderVerificationGuardsTest(unittest.TestCase):
    def _make_slider(self, page):
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "unit_test_account"
        slider.page = page
        slider.last_verification_feedback = {}
        slider._merge_runtime_feedback = lambda *_args, **_kwargs: None
        slider._save_debug_snapshot = lambda *_args, **_kwargs: None
        slider._check_login_success_by_element = lambda _page: False
        slider._probe_context_login_during_slider = lambda _page=None: (False, {})
        return slider

    def _make_success_record(self, user_id, *, distance=258.0, server_judge_wait=2.0):
        return {
            "success": True,
            "user_id": user_id,
            "distance": distance,
            "profile_id": "win_chrome_147_1600x900",
            "headless": True,
            "overshoot_ratio": 1.04,
            "base_delay": 0.0075,
            "acceleration_curve": 1.74,
            "y_jitter_max": 1.48,
            "total_steps": 34,
            "slide_behavior": {
                "approach_offset_x": -24.9,
                "approach_offset_y": 12.6,
                "approach_steps": 10,
                "approach_pause": 0.11,
                "precision_steps": 9,
                "precision_pause": 0.10,
                "skip_hover": False,
                "hover_pause": 0.24,
                "pre_down_pause": 0.12,
                "post_down_pause": 0.14,
                "pre_up_pause": 0.06,
                "post_up_pause": 0.03,
                "delay_variation": [0.91, 1.06],
                "server_judge_wait": server_judge_wait,
                "total_elapsed_time": 4.2,
            },
            "verification_result": {
                "status": "success",
                "profile_id": "win_chrome_147_1600x900",
                "headless": True,
            },
        }

    def test_check_page_changed_does_not_treat_punish_url_as_success(self):
        page = _FakePage(
            title="闲鱼",
            url="https://h5api.m.goofish.com/mtop.taobao.idlemessage.pc.login.token/punish?x5secdata=abc123",
        )
        slider = self._make_slider(page)

        self.assertFalse(slider.check_page_changed())

    def test_check_page_changed_accepts_logged_in_page(self):
        page = _FakePage(
            title="闲鱼消息",
            url="https://www.goofish.com/im",
        )
        slider = self._make_slider(page)

        self.assertTrue(slider.check_page_changed())

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_check_verification_success_fast_rejects_punish_after_container_missing(self, _mock_sleep):
        page = _FakePage(
            title="闲鱼",
            url="https://h5api.m.goofish.com/mtop.taobao.idlemessage.pc.login.token/punish?x5secdata=abc123",
            selectors={
                ".nc-container": None,
            },
        )
        slider = self._make_slider(page)
        slider._detect_special_captcha_block = lambda _page=None: {
            "kind": "punish_captcha",
            "message": "当前命中阿里验证码拦截处罚页（pureCaptcha），且页面不存在可操作滑块",
            "url": page.url,
            "title": page.title(),
        }
        slider.check_verification_failure = lambda: False
        slider.check_page_changed = lambda: False

        result = slider.check_verification_success_fast(_FakeElement())

        self.assertFalse(result)
        self.assertEqual(slider.last_verification_feedback.get("status"), "hard_block")
        self.assertEqual(slider.last_verification_feedback.get("source"), "punish_captcha")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_wait_for_context_login_does_not_finish_while_verification_page_still_visible_and_cookies_incomplete(self, _mock_sleep):
        page = _FakePage(title="扫码验证", url="https://www.taobao.com/")
        verify_frame = _FakeVerificationFrame(
            verification_type="qr_verify",
            verify_url="https://www.taobao.com/",
        )
        success_cookies = {
            "unb": "u",
            "sgcookie": "s",
            "cookie2": "c2",
            "_m_h5_tk": "tk",
            "_m_h5_tk_enc": "tk_enc",
            "t": "t_cookie",
        }
        slider = self._make_slider(page)
        slider._select_monitor_page = lambda _context, fallback_page=None: fallback_page or page
        slider._attempt_solve_slider_on_page = lambda _page: False
        slider._probe_context_login_success = lambda _context, _page: (True, page, dict(success_cookies))
        slider._detect_pending_identity_verification_cookie_state = lambda _cookies: []
        slider._detect_qr_code_verification = lambda _page: (True, verify_frame)
        slider._verification_target_is_timed_out = lambda _frame, fallback_page=None: False
        slider._notify_verification_required = lambda *_args, **_kwargs: None

        login_success, success_page = slider._wait_for_context_login(
            context=object(),
            fallback_page=page,
            max_wait_time=1,
            check_interval=1,
            verification_type="qr_verify",
            verification_url=verify_frame.verify_url,
        )

        self.assertFalse(login_success)
        self.assertIs(success_page, page)

    def test_finalize_logged_in_cookies_fails_when_session_still_unready(self):
        page = _FakePage(title="闲鱼消息", url="https://www.goofish.com/im")
        cookies_missing_cna = {
            "unb": "u",
            "sgcookie": "s",
            "cookie2": "c2",
            "_m_h5_tk": "tk",
            "_m_h5_tk_enc": "tk_enc",
            "t": "t_cookie",
        }
        slider = self._make_slider(page)
        slider.last_login_error = ""
        slider._snapshot_context_cookies = lambda _context, page=None: dict(cookies_missing_cna)
        slider._stabilize_logged_in_context_cookies = lambda _context, _page, scene=None: dict(cookies_missing_cna)
        def _warmup(_context, _page, scene=None, initial_cookies=None):
            slider.last_browser_cookie_warmup_session_unready = True
            return dict(cookies_missing_cna)
        slider._perform_browser_cookie_warmup_probes = _warmup
        slider._consume_browser_cookie_warmup_verification_hint = lambda *_args, **_kwargs: None
        slider._handle_pending_identity_verification_state = lambda *_args, **_kwargs: None
        slider._log_cookie_snapshot_integrity = lambda *_args, **_kwargs: None

        def _fail_login(message):
            slider.last_login_error = message
            return None

        slider._fail_login = _fail_login

        result = slider._finalize_logged_in_cookies(
            context=object(),
            page=page,
            scene="单测收口",
        )

        self.assertIsNone(result)
        self.assertIn("服务端Session仍未就绪", slider.last_login_error)

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_find_slider_elements_reactivates_recoverable_punish_shell(self, _mock_sleep):
        page = _RecoverablePunishPage()
        slider = self._make_slider(page)

        slider_container, slider_button, slider_track = slider.find_slider_elements()

        self.assertTrue(page.activated)
        self.assertIsNotNone(slider_container)
        self.assertIsNotNone(slider_button)
        self.assertIsNotNone(slider_track)
        self.assertNotEqual(slider.last_verification_feedback.get("status"), "hard_block")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_solve_slider_recovers_recoverable_punish_shell_before_hard_block(self, _mock_sleep):
        page = _RecoverablePunishPage()
        slider = self._make_slider(page)
        slider.enable_learning = False
        slider.headless = True
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "token_refresh"
        slider._KEY_COOKIE_NAMES = set()
        slider.current_trajectory_data = {
            "random_params": {"strategy": "unit_test"},
            "trajectory_points": [],
            "total_steps": 1,
            "distance": 258,
            "final_left_px": 258,
        }
        slider._snapshot_context_cookies = lambda: {}
        slider._harden_password_slider_runtime = lambda *_args, **_kwargs: None
        slider.calculate_slide_distance = lambda *_args, **_kwargs: 258
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_args, **_kwargs: True
        slider._probe_context_login_during_slider = lambda *_args, **_kwargs: (False, None)
        slider._save_failure_record = lambda *_args, **_kwargs: None
        slider._save_debug_snapshot = lambda *_args, **_kwargs: None
        slider._analyze_failure = lambda attempt, slide_distance, data: {
            "attempt": attempt,
            "slide_distance": slide_distance,
            "total_steps": data.get("total_steps", 0),
            "final_left_px": data.get("final_left_px", 0),
            "verification_feedback": dict(slider.last_verification_feedback),
        }

        def _fake_check_verification_success(_slider_button):
            slider.last_verification_feedback = {
                "status": "failure",
                "source": "keyword",
                "message": "验证失败，点击框体重试",
                "fail_code": "unit1",
            }
            return False

        slider.check_verification_success_fast = _fake_check_verification_success

        result = slider.solve_slider(max_retries=1)

        self.assertFalse(result)
        self.assertTrue(page.activated)
        self.assertEqual(slider.last_verification_feedback.get("source"), "keyword")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep")
    def test_find_slider_elements_waits_for_punish_slider_dom_before_hard_block(self, mock_sleep):
        page = _DelayedPunishSliderPage()
        mock_sleep.side_effect = lambda *_args, **_kwargs: page.advance()
        slider = self._make_slider(page)

        slider_container, slider_button, slider_track = slider.find_slider_elements()

        self.assertIsNotNone(slider_container)
        self.assertIsNotNone(slider_button)
        self.assertIsNotNone(slider_track)
        self.assertNotEqual(slider.last_verification_feedback.get("status"), "hard_block")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep")
    def test_solve_slider_waits_for_punish_slider_dom_before_hard_block(self, mock_sleep):
        page = _DelayedPunishSliderPage()
        mock_sleep.side_effect = lambda *_args, **_kwargs: page.advance()
        slider = self._make_slider(page)
        slider.enable_learning = False
        slider.headless = True
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "token_refresh"
        slider._KEY_COOKIE_NAMES = set()
        slider.current_trajectory_data = {
            "random_params": {"strategy": "unit_test"},
            "trajectory_points": [],
            "total_steps": 1,
            "distance": 258,
            "final_left_px": 258,
        }
        slider._snapshot_context_cookies = lambda: {}
        slider._harden_password_slider_runtime = lambda *_args, **_kwargs: None
        slider.calculate_slide_distance = lambda *_args, **_kwargs: 258
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_args, **_kwargs: True
        slider._probe_context_login_during_slider = lambda *_args, **_kwargs: (False, None)
        slider._save_failure_record = lambda *_args, **_kwargs: None
        slider._save_debug_snapshot = lambda *_args, **_kwargs: None
        slider._analyze_failure = lambda attempt, slide_distance, data: {
            "attempt": attempt,
            "slide_distance": slide_distance,
            "total_steps": data.get("total_steps", 0),
            "final_left_px": data.get("final_left_px", 0),
            "verification_feedback": dict(slider.last_verification_feedback),
        }

        def _fake_check_verification_success(_slider_button):
            slider.last_verification_feedback = {
                "status": "failure",
                "source": "keyword",
                "message": "楠岃瘉澶辫触",
                "fail_code": "unit_delayed",
            }
            return False

        slider.check_verification_success_fast = _fake_check_verification_success

        result = slider.solve_slider(max_retries=1)

        self.assertFalse(result)
        self.assertEqual(slider.last_verification_feedback.get("source"), "keyword")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_is_hard_block_page_allows_recoverable_punish_shell(self, _mock_sleep):
        page = _RecoverablePunishPage()
        slider = self._make_slider(page)

        result = slider._is_hard_block_page(page)

        self.assertFalse(result)
        self.assertTrue(page.activated)

    @mock.patch("utils.xianyu_slider_stealth.time.sleep")
    def test_is_hard_block_page_waits_for_delayed_punish_slider_dom(self, mock_sleep):
        page = _DelayedPunishSliderPage()
        mock_sleep.side_effect = lambda *_args, **_kwargs: page.advance()
        slider = self._make_slider(page)

        result = slider._is_hard_block_page(page)

        self.assertFalse(result)

    def test_get_learning_history_with_fallback_filters_token_refresh_samples_only(self):
        slider = self._make_slider(_FakePage())
        slider.headless = True
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "token_refresh"

        with tempfile.TemporaryDirectory() as tmpdir:
            current_history_path = os.path.join(tmpdir, "probe_scene_success.json")
            password_history_path = os.path.join(tmpdir, "global_password_success.json")
            cookie_history_path = os.path.join(tmpdir, "global_cookie_import_success.json")
            keepalive_history_path = os.path.join(tmpdir, "global_token_refresh_keepalive_success.json")

            with open(current_history_path, "w", encoding="utf-8") as handle:
                json.dump([self._make_success_record("current_token_refresh_sample")], handle)
            with open(password_history_path, "w", encoding="utf-8") as handle:
                json.dump([self._make_success_record("password_sample")], handle)
            with open(cookie_history_path, "w", encoding="utf-8") as handle:
                json.dump([self._make_success_record("cookie_sample")], handle)
            with open(keepalive_history_path, "w", encoding="utf-8") as handle:
                json.dump([self._make_success_record("keepalive_sample")], handle)

            slider.success_history_file = current_history_path

            history = slider._get_learning_history_with_fallback(reference_distance=258.0)

        user_ids = {record.get("user_id") for record in history}
        self.assertEqual(user_ids, {"current_token_refresh_sample", "keepalive_sample"})

    def test_save_success_record_persists_trigger_scene_and_server_wait(self):
        slider = self._make_slider(_FakePage())
        slider.profile_id = "win_chrome_147_1600x900"
        slider.headless = True
        slider.risk_trigger_scene = "token_refresh"

        with tempfile.TemporaryDirectory() as tmpdir:
            slider.success_history_file = os.path.join(tmpdir, "token_refresh_success.json")
            slider._save_success_record(
                {
                    "distance": 258.0,
                    "total_steps": 34,
                    "model": "physics_fast_learned",
                    "random_params": {
                        "overshoot_ratio": 1.04,
                        "base_delay": 0.0075,
                        "acceleration_curve": 1.74,
                        "y_jitter_max": 1.48,
                        "random_state_snapshot": [1, 2, 3],
                    },
                    "slide_behavior": {
                        "approach_offset_x": -24.9,
                        "approach_offset_y": 12.6,
                        "approach_steps": 10,
                        "approach_pause": 0.11,
                        "precision_steps": 9,
                        "precision_pause": 0.10,
                        "skip_hover": False,
                        "hover_pause": 0.24,
                        "pre_down_pause": 0.12,
                        "post_down_pause": 0.14,
                        "pre_up_pause": 0.06,
                        "post_up_pause": 0.03,
                        "delay_variation": [0.91, 1.06],
                        "server_judge_wait": 9.25,
                        "total_elapsed_time": 4.2,
                    },
                    "trajectory_points": [],
                    "final_left_px": 258,
                    "verification_result": {
                        "status": "success",
                        "profile_id": "win_chrome_147_1600x900",
                        "headless": True,
                    },
                }
            )

            with open(slider.success_history_file, "r", encoding="utf-8") as handle:
                saved = json.load(handle)

        self.assertEqual(saved[0]["trigger_scene"], "token_refresh")
        self.assertEqual(saved[0]["slide_behavior"]["server_judge_wait"], 9.25)

    def test_optimize_trajectory_params_learns_server_judge_wait(self):
        slider = self._make_slider(_FakePage())
        slider.enable_learning = True
        slider.headless = True
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "token_refresh"
        slider.trajectory_params = {"fallback": True}
        slider._get_learning_history_with_fallback = lambda reference_distance=None: [
            self._make_success_record("sample_a", server_judge_wait=8.8),
            self._make_success_record("sample_b", server_judge_wait=9.2),
            self._make_success_record("sample_c", server_judge_wait=9.6),
        ]

        optimized = slider._optimize_trajectory_params(reference_distance=258.0)

        self.assertIn("server_judge_wait", optimized["learned_behavior"])
        wait_range = optimized["learned_behavior"]["server_judge_wait"]
        self.assertLess(wait_range[0], wait_range[1])
        self.assertGreaterEqual(wait_range[0], 8.0)
        self.assertLessEqual(wait_range[1], 10.5)

    def test_generate_human_trajectory_attempt_two_handles_high_learned_step_floor(self):
        slider = self._make_slider(_FakePage())
        slider.enable_learning = True
        slider.headless = True
        slider.slider_max_retries = 3
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "token_refresh"
        slider._should_prefer_docker_conservative_profile = lambda has_learning: False
        slider._use_headless_stable_profile = lambda: False
        slider._generate_physics_trajectory_with_params = (
            lambda distance, overshoot_ratio, steps, base_delay, acceleration_curve, y_jitter_max: [
                (distance, 0, 0)
            ] * steps
        )
        slider._optimize_trajectory_params = lambda reference_distance=None: {
            "learning_enabled": True,
            "history_count": 3,
            "learned_overshoot_range": (1.03, 1.09),
            "learned_delay_range": (0.0098, 0.0128),
            "learned_curve_range": (1.66, 1.86),
            "learned_jitter_range": (1.7, 2.5),
            "learned_steps_range": (39, 40),
        }

        trajectory = slider.generate_human_trajectory(258.0, attempt=2)

        self.assertTrue(trajectory)
        self.assertGreaterEqual(slider.current_trajectory_data["random_params"]["steps"], 39)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux browser cache layout")
    def test_project_browser_finds_current_chrome_for_testing_layout(self):
        slider = self._make_slider(_FakePage())
        with tempfile.TemporaryDirectory() as cache:
            slider.playwright_browser_cache_dir = cache
            slider.playwright_browser_name = "chromium"
            for revision in (1217, 1248):
                directory = os.path.join(cache, f"chromium-{revision}", "chrome-linux64")
                os.makedirs(directory)
                with open(os.path.join(directory, "chrome"), "wb") as executable:
                    executable.write(b"browser fixture")

            expected = os.path.join(cache, "chromium-1248", "chrome-linux64", "chrome")
            self.assertEqual(slider._find_project_browser_executable(), expected)

    def test_init_browser_uses_account_persistent_profile_when_enabled(self):
        class _FakeBrowser:
            def is_connected(self):
                return True

            def close(self):
                return None

        class _FakePageForInit:
            def close(self):
                return None

        class _FakePersistentContext:
            def __init__(self):
                self.browser = _FakeBrowser()
                self.page = _FakePageForInit()
                self.added_cookies = []

            def add_cookies(self, payload):
                self.added_cookies.extend(payload)

            def new_page(self):
                return self.page

            def close(self):
                return None

        class _FakeChromium:
            def __init__(self, context):
                self.context = context
                self.launch_called = False
                self.persistent_calls = []

            def launch(self, **_kwargs):
                self.launch_called = True
                raise AssertionError("should prefer launch_persistent_context")

            def launch_persistent_context(self, user_data_dir, **kwargs):
                self.persistent_calls.append(
                    {
                        "user_data_dir": user_data_dir,
                        "kwargs": kwargs,
                    }
                )
                return self.context

        class _FakePlaywright:
            def __init__(self, chromium):
                self.chromium = chromium

            def start(self):
                return self

            def stop(self):
                return None

        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "persistent_profile_unit_test"
        slider.headless = True
        slider.browser_channel = None
        slider.executable_path = None
        slider.page = None
        slider.browser = None
        slider.context = None
        slider.playwright = None
        slider.automation_backend = "playwright"
        slider.profile_id = "unassigned"
        slider.proxy_config = {}
        slider.use_account_persistent_profile = True
        slider.account_persistent_profile_dir = None
        slider._cleanup_on_init_failure = lambda: None
        slider._should_prefer_project_browser_for_playwright = lambda: False
        slider._ensure_project_playwright_browser = lambda: None
        slider._build_playwright_proxy_settings = lambda: None
        slider._build_initial_cookie_payload = lambda: []
        slider._install_stealth_init_script = lambda *_args, **_kwargs: None
        slider._get_random_browser_features = lambda: {
            "profile_id": "win_chrome_147_1600x900",
            "user_agent": "unit-test-agent",
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "color_scheme": "light",
            "accept_lang": "zh-CN,zh;q=0.9",
            "lang": "zh-CN",
            "window_size": "1600,900",
            "viewport_width": 1600,
            "viewport_height": 900,
            "device_scale_factor": 1,
            "is_mobile": False,
            "has_touch": False,
        }

        fake_context = _FakePersistentContext()
        fake_chromium = _FakeChromium(fake_context)
        fake_playwright = _FakePlaywright(fake_chromium)
        slider._get_sync_playwright_factory = lambda: (lambda: fake_playwright)

        slider.init_browser()

        self.assertFalse(fake_chromium.launch_called)
        self.assertEqual(len(fake_chromium.persistent_calls), 1)
        self.assertEqual(
            fake_chromium.persistent_calls[0]["user_data_dir"],
            os.path.join(os.getcwd(), "browser_data", f"user_{slider.pure_user_id}"),
        )
        self.assertIs(slider.context, fake_context)
        self.assertIs(slider.page, fake_context.page)


    def test_init_browser_retries_persistent_profile_after_stale_singleton_cleanup(self):
        class _FakeBrowser:
            def is_connected(self):
                return True

        class _FakePageForInit:
            def close(self):
                return None

        class _FakePersistentContext:
            def __init__(self):
                self.browser = _FakeBrowser()
                self.page = _FakePageForInit()
                self.added_cookies = []

            def add_cookies(self, payload):
                self.added_cookies.extend(payload)

            def new_page(self):
                return self.page

            def close(self):
                return None

        class _FakeChromium:
            def __init__(self, context):
                self.context = context
                self.launch_called = False
                self.persistent_calls = []

            def launch(self, **_kwargs):
                self.launch_called = True
                raise AssertionError("should retry launch_persistent_context before fallback launch")

            def launch_persistent_context(self, user_data_dir, **kwargs):
                self.persistent_calls.append(
                    {
                        "user_data_dir": user_data_dir,
                        "kwargs": kwargs,
                    }
                )
                if len(self.persistent_calls) == 1:
                    raise RuntimeError(
                        "BrowserType.launch_persistent_context: "
                        "The profile appears to be in use by another Chromium process"
                    )
                return self.context

        class _FakePlaywright:
            def __init__(self, chromium):
                self.chromium = chromium

            def start(self):
                return self

        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "persistent_profile_retry_unit_test"
        slider.headless = True
        slider.browser_channel = None
        slider.executable_path = None
        slider.page = None
        slider.browser = None
        slider.context = None
        slider.playwright = None
        slider.automation_backend = "playwright"
        slider.profile_id = "unassigned"
        slider.proxy_config = {}
        slider.use_account_persistent_profile = True
        slider.account_persistent_profile_dir = None
        slider._cleanup_on_init_failure = lambda: None
        slider._should_prefer_project_browser_for_playwright = lambda: False
        slider._ensure_project_playwright_browser = lambda: None
        slider._build_playwright_proxy_settings = lambda: None
        slider._build_initial_cookie_payload = lambda: []
        slider._install_stealth_init_script = lambda *_args, **_kwargs: None
        slider._try_cleanup_stale_chromium_singleton_lock = lambda _profile_dir: True
        slider._get_random_browser_features = lambda: {
            "profile_id": "win_chrome_147_1600x900",
            "user_agent": "unit-test-agent",
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "color_scheme": "light",
            "accept_lang": "zh-CN,zh;q=0.9",
            "lang": "zh-CN",
            "window_size": "1600,900",
            "viewport_width": 1600,
            "viewport_height": 900,
            "device_scale_factor": 1,
            "is_mobile": False,
            "has_touch": False,
        }

        fake_context = _FakePersistentContext()
        fake_chromium = _FakeChromium(fake_context)
        fake_playwright = _FakePlaywright(fake_chromium)
        slider._get_sync_playwright_factory = lambda: (lambda: fake_playwright)

        page = slider.init_browser()

        self.assertEqual(len(fake_chromium.persistent_calls), 2)
        self.assertFalse(fake_chromium.launch_called)
        self.assertIs(slider.context, fake_context)
        self.assertIs(slider.page, fake_context.page)
        self.assertIs(page, fake_context.page)
        self.assertIsNone(slider.browser)

    def test_init_browser_falls_back_when_stale_singleton_cleanup_not_allowed(self):
        class _FakePageForInit:
            pass

        class _FakeContext:
            def __init__(self):
                self.page = _FakePageForInit()
                self.added_cookies = []

            def add_cookies(self, payload):
                self.added_cookies.extend(payload)

            def new_page(self):
                return self.page

            def close(self):
                return None

        class _FakeBrowser:
            def __init__(self, context):
                self.context = context

            def is_connected(self):
                return True

            def new_context(self, **_kwargs):
                return self.context

            def close(self):
                return None

        class _FakeChromium:
            def __init__(self, context):
                self.context = context
                self.launch_called = False
                self.persistent_calls = []

            def launch(self, **_kwargs):
                self.launch_called = True
                return _FakeBrowser(self.context)

            def launch_persistent_context(self, user_data_dir, **kwargs):
                self.persistent_calls.append(
                    {
                        "user_data_dir": user_data_dir,
                        "kwargs": kwargs,
                    }
                )
                raise RuntimeError(
                    "BrowserType.launch_persistent_context: "
                    "The profile appears to be in use by another Chromium process"
                )

        class _FakePlaywright:
            def __init__(self, chromium):
                self.chromium = chromium

            def start(self):
                return self

            def stop(self):
                return None

        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "persistent_profile_fallback_unit_test"
        slider.headless = True
        slider.browser_channel = None
        slider.executable_path = None
        slider.page = None
        slider.browser = None
        slider.context = None
        slider.playwright = None
        slider.automation_backend = "playwright"
        slider.profile_id = "unassigned"
        slider.proxy_config = {}
        slider.use_account_persistent_profile = True
        slider.account_persistent_profile_dir = None
        slider._cleanup_on_init_failure = lambda: None
        slider._should_prefer_project_browser_for_playwright = lambda: False
        slider._ensure_project_playwright_browser = lambda: None
        slider._build_playwright_proxy_settings = lambda: None
        slider._build_initial_cookie_payload = lambda: []
        slider._install_stealth_init_script = lambda *_args, **_kwargs: None
        slider._try_cleanup_stale_chromium_singleton_lock = lambda _profile_dir: False
        slider._get_random_browser_features = lambda: {
            "profile_id": "win_chrome_147_1600x900",
            "user_agent": "unit-test-agent",
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "color_scheme": "light",
            "accept_lang": "zh-CN,zh;q=0.9",
            "lang": "zh-CN",
            "window_size": "1600,900",
            "viewport_width": 1600,
            "viewport_height": 900,
            "device_scale_factor": 1,
            "is_mobile": False,
            "has_touch": False,
        }

        fake_context = _FakeContext()
        fake_chromium = _FakeChromium(fake_context)
        fake_playwright = _FakePlaywright(fake_chromium)
        slider._get_sync_playwright_factory = lambda: (lambda: fake_playwright)

        page = slider.init_browser()

        self.assertEqual(len(fake_chromium.persistent_calls), 1)
        self.assertTrue(fake_chromium.launch_called)
        self.assertIs(slider.context, fake_context)
        self.assertIs(slider.page, fake_context.page)
        self.assertIs(page, fake_context.page)

    def test_try_cleanup_stale_chromium_singleton_lock_removes_only_local_dead_lock(self):
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "singleton_cleanup_unit_test"
        slider._get_current_hostname = lambda: "local-host"
        slider._is_process_alive = lambda pid: False
        removed_paths = []
        profile_dir = os.path.join(os.getcwd(), "browser_data", "user_local_dead_lock")

        with mock.patch("utils.xianyu_slider_stealth.os.path.islink", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.readlink", return_value="local-host-4321"), \
             mock.patch("utils.xianyu_slider_stealth.os.path.lexists", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.unlink", side_effect=lambda path: removed_paths.append(path)):
            cleaned = slider._try_cleanup_stale_chromium_singleton_lock(profile_dir)

        self.assertTrue(cleaned)
        self.assertEqual(
            removed_paths,
            [
                os.path.join(profile_dir, "SingletonLock"),
                os.path.join(profile_dir, "SingletonCookie"),
                os.path.join(profile_dir, "SingletonSocket"),
            ],
        )

    def test_try_cleanup_stale_chromium_singleton_lock_allows_dead_docker_container_rollover_lock(self):
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "singleton_cleanup_container_rollover_test"
        slider._get_current_hostname = lambda: "a94804069a5e"
        slider._is_process_alive = lambda pid: False
        removed_paths = []
        profile_dir = os.path.join(os.getcwd(), "browser_data", "user_container_rollover_lock")

        with mock.patch("utils.xianyu_slider_stealth.os.path.islink", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.readlink", return_value="2d33e833c324-911"), \
             mock.patch("utils.xianyu_slider_stealth.os.path.lexists", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.unlink", side_effect=lambda path: removed_paths.append(path)):
            cleaned = slider._try_cleanup_stale_chromium_singleton_lock(profile_dir)

        self.assertTrue(cleaned)
        self.assertEqual(
            removed_paths,
            [
                os.path.join(profile_dir, "SingletonLock"),
                os.path.join(profile_dir, "SingletonCookie"),
                os.path.join(profile_dir, "SingletonSocket"),
            ],
        )

    def test_try_cleanup_stale_chromium_singleton_lock_skips_foreign_host_lock(self):
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "singleton_cleanup_foreign_host_test"
        slider._get_current_hostname = lambda: "local-host"
        slider._is_process_alive = lambda pid: False
        removed_paths = []
        profile_dir = os.path.join(os.getcwd(), "browser_data", "user_foreign_host_lock")

        with mock.patch("utils.xianyu_slider_stealth.os.path.islink", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.readlink", return_value="remote-host-4321"), \
             mock.patch("utils.xianyu_slider_stealth.os.path.lexists", return_value=True), \
             mock.patch("utils.xianyu_slider_stealth.os.unlink", side_effect=lambda path: removed_paths.append(path)):
            cleaned = slider._try_cleanup_stale_chromium_singleton_lock(profile_dir)

        self.assertFalse(cleaned)
        self.assertEqual(removed_paths, [])

    def test_detect_post_slider_blocking_state_ignores_detached_punish_frame(self):
        page = _FakePage(
            title="闂查奔娑堟伅",
            url="https://www.goofish.com/im",
        )
        detached_frame = _DetachedPunishFrame()
        slider = self._make_slider(page)
        slider._detected_slider_frame = detached_frame

        result = slider._detect_post_slider_blocking_state(detached_frame)

        self.assertIsNone(result)
        self.assertEqual(slider.last_verification_feedback, {})

    def test_check_page_changed_rejects_im_page_with_visible_slider(self):
        page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={"#baxia-dialog-content": _FakeElement(visible=True)},
        )
        slider = self._make_slider(page)

        self.assertFalse(slider.check_page_changed())

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_probe_context_login_success_rejects_seeded_expired_cookies_while_slider_visible(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
            "_m_h5_tk": "expired_tk",
            "t": "expired_t",
        }
        monitor_page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={"#baxia-dialog-content": _FakeElement(visible=True)},
        )

        class _FailIfNewPageContext:
            def __init__(self):
                self.pages = [monitor_page]
                self.new_page_called = False

            def new_page(self):
                self.new_page_called = True
                raise AssertionError("监控页仍有滑块且认证 Cookie 未刷新时不应新开 probe_page 绕过")

        context = _FailIfNewPageContext()
        slider = self._make_slider(monitor_page)
        slider.context = context
        slider._seeded_login_cookie_baseline = dict(expired_cookies)
        slider._snapshot_context_cookies = lambda _ctx, page=None: dict(expired_cookies)

        ok, active_page, cookies = slider._probe_context_login_success(context, monitor_page)

        self.assertFalse(ok)
        self.assertIs(active_page, monitor_page)
        self.assertEqual(cookies, expired_cookies)
        self.assertFalse(context.new_page_called)

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_probe_context_login_success_rejects_probe_page_with_unchanged_seeded_cookies(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
            "_m_h5_tk": "fresh_guest_tk_only",
        }
        monitor_page = _FakePage(
            title="安全验证",
            url="https://passport.goofish.com/iv/verify",
        )

        class _ProbePage(_FakePage):
            def __init__(self):
                super().__init__(title="聊天_闲鱼", url="https://www.goofish.com/im")
                self.closed = False

            def goto(self, url, **_kwargs):
                self.url = url

            def close(self):
                self.closed = True

        probe_page = _ProbePage()

        class _FakeContext:
            def __init__(self):
                self.pages = [monitor_page]

            def new_page(self):
                return probe_page

        context = _FakeContext()
        slider = self._make_slider(monitor_page)
        slider.context = context
        slider._pre_login_cookie_baseline = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
            "_m_h5_tk": "old_tk",
        }
        slider._snapshot_context_cookies = lambda _ctx, page=None: dict(expired_cookies)

        ok, active_page, _ = slider._probe_context_login_success(context, monitor_page)

        self.assertFalse(ok)
        self.assertIs(active_page, monitor_page)
        self.assertTrue(probe_page.closed)

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_probe_context_login_success_accepts_refreshed_auth_cookies_and_returns_live_page(self, _mock_sleep):
        old_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
        }
        fresh_cookies = {
            "unb": "40888888",
            "cookie2": "new_cookie2_after_verify",
            "sgcookie": "new_sgcookie",
            "havana_lgc2_77": "new_havana_ticket",
        }
        monitor_page = _FakePage(
            title="安全验证",
            url="https://passport.goofish.com/iv/verify",
        )

        class _ProbePage(_FakePage):
            def __init__(self):
                super().__init__(title="聊天_闲鱼", url="https://www.goofish.com/im")
                self.closed = False

            def goto(self, url, **_kwargs):
                self.url = url

            def close(self):
                self.closed = True

        probe_page = _ProbePage()

        class _FakeContext:
            def __init__(self):
                self.pages = [monitor_page]

            def new_page(self):
                return probe_page

        context = _FakeContext()
        slider = self._make_slider(monitor_page)
        slider.context = context
        slider._pre_login_cookie_baseline = dict(old_cookies)
        slider._snapshot_context_cookies = lambda _ctx, page=None: dict(fresh_cookies)

        ok, active_page, cookies = slider._probe_context_login_success(context, monitor_page)

        self.assertTrue(ok)
        self.assertIs(active_page, monitor_page)
        self.assertIsNot(active_page, probe_page)
        self.assertTrue(probe_page.closed)
        self.assertEqual(cookies["havana_lgc2_77"], "new_havana_ticket")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_solve_slider_does_not_override_explicit_failure_with_seeded_expired_cookies(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
            "_m_h5_tk": "expired_tk",
            "t": "expired_t",
        }
        page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={
                "#baxia-dialog-content": _FakeElement(visible=True),
                ".nc-container": _FakeElement(visible=True),
                "#nc_1_n1z": _FakeElement(visible=True),
            },
        )

        class _FakeContext:
            def __init__(self):
                self.pages = [page]
                self.new_page_calls = 0

            def new_page(self):
                self.new_page_calls += 1
                p = _FakePage(title="聊天_闲鱼", url="https://www.goofish.com/im")
                p.goto = lambda *_a, **_kw: None
                p.close = lambda: None
                return p

        context = _FakeContext()
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "40888888"
        slider.page = page
        slider.context = context
        slider.enable_learning = True
        slider.headless = True
        slider.auto_slider_enabled = True
        slider.profile_id = "win_chrome_151_1536x864"
        slider.risk_trigger_scene = "token_refresh"
        slider._slider_refresh_mode = True
        slider._seeded_login_cookie_baseline = dict(expired_cookies)
        slider._pre_login_cookie_baseline = dict(expired_cookies)
        slider.last_verification_feedback = {}
        slider.current_trajectory_data = {
            "random_params": {"strategy": "learned_with_jitter"},
            "trajectory_points": [],
            "total_steps": 42,
            "distance": 312,
            "final_left_px": 312,
        }
        slider._merge_runtime_feedback = lambda *_a, **_kw: None
        slider._save_debug_snapshot = lambda *_a, **_kw: None
        slider._check_login_success_by_element = lambda _p: False
        slider._detect_special_captcha_block = lambda _p=None: None
        slider._wait_for_punish_slider_dom_ready_if_needed = lambda _p, block, _s="": block
        slider._recover_punish_slider_shell_if_possible = lambda _p, block, _s="": block
        slider._harden_password_slider_runtime = lambda *_a, **_kw: None
        slider._snapshot_context_cookies = lambda *_a, **_kw: dict(expired_cookies)
        slider.find_slider_elements = lambda *_a, **_kw: (_FakeElement(), _FakeElement(), _FakeElement())
        slider.reset_slider = lambda: True
        slider.calculate_slide_distance = lambda *_a, **_kw: 312
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_a, **_kw: True

        saved_success = []
        saved_failures = []
        attempts_checked = []
        slider._save_success_record = lambda data: saved_success.append(data)
        slider._save_failure_record = lambda data, info: saved_failures.append(info)
        slider._should_abort_slider_retry_after_failure = lambda: (False, "")
        slider._analyze_failure = lambda attempt, slide_distance, data: {
            "attempt": attempt,
            "slide_distance": slide_distance,
            "total_steps": data.get("total_steps", 0),
            "final_left_px": data.get("final_left_px", 0),
            "verification_feedback": dict(slider.last_verification_feedback),
        }

        def _explicit_failure(_button):
            attempts_checked.append(len(attempts_checked) + 1)
            slider.last_verification_feedback = {
                "status": "failure",
                "source": "keyword",
                "message": "验证失败，点击框体重试",
            }
            return False

        slider.check_verification_success_fast = _explicit_failure

        result = slider.solve_slider(max_retries=2)

        self.assertFalse(result)
        self.assertEqual(len(attempts_checked), 2)
        self.assertEqual(saved_success, [])
        self.assertEqual(len(saved_failures), 2)
        self.assertEqual(context.new_page_calls, 0)

    def test_finalize_logged_in_cookies_scene_label_avoids_duplicate_suffix(self):
        page = _FakePage(title="聊天_闲鱼", url="https://www.goofish.com/im")
        cookies_missing_havana = {
            "unb": "40888888",
            "sgcookie": "s",
            "cookie2": "c2",
            "_m_h5_tk": "tk",
            "_m_h5_tk_enc": "tk_enc",
            "t": "t_cookie",
            "cna": "cna_val",
            "_tb_token_": "tb",
        }
        slider = self._make_slider(page)
        slider.last_login_error = ""
        slider._snapshot_context_cookies = lambda _context, page=None, **_kw: dict(cookies_missing_havana)
        slider._stabilize_logged_in_context_cookies = lambda _context, _page, scene=None: dict(cookies_missing_havana)

        def _warmup(_context, _page, scene=None, initial_cookies=None):
            slider.last_browser_cookie_warmup_session_unready = True
            return dict(cookies_missing_havana)

        slider._perform_browser_cookie_warmup_probes = _warmup
        slider._consume_browser_cookie_warmup_verification_hint = lambda *_args, **_kwargs: None
        slider._handle_pending_identity_verification_state = lambda *_args, **_kwargs: None
        integrity_labels = []
        slider._log_cookie_snapshot_integrity = lambda _cookies, label: integrity_labels.append(label)

        def _fail_login(message):
            slider.last_login_error = message
            return None

        slider._fail_login = _fail_login

        result = slider._finalize_logged_in_cookies(
            context=object(),
            page=page,
            scene="密码登录完成",
        )

        self.assertIsNone(result)
        self.assertEqual(
            slider.last_login_error,
            "密码登录完成后关键Cookie仍未齐全，服务端Session仍未就绪: havana_lgc2_77",
        )
        self.assertNotIn("完成后后", slider.last_login_error)
        self.assertEqual(integrity_labels, ["密码登录完成后"])

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_solve_slider_cookie_poll_timeout_rejects_stale_context_probe(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
            "sgcookie": "expired_sgcookie",
            "_m_h5_tk": "expired_tk",
            "t": "expired_t",
        }
        page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={
                "#baxia-dialog-content": _FakeElement(visible=True),
            },
        )

        class _FakeContext:
            def __init__(self):
                self.pages = [page]

            def new_page(self):
                p = _FakePage(title="聊天_闲鱼", url="https://www.goofish.com/im")
                p.goto = lambda *_a, **_kw: None
                p.close = lambda: None
                return p

        context = _FakeContext()
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "40888888"
        slider.page = page
        slider.context = context
        slider.enable_learning = True
        slider.headless = True
        slider.auto_slider_enabled = True
        slider.profile_id = "win_chrome_151_1536x864"
        slider.risk_trigger_scene = "token_refresh"
        slider._slider_refresh_mode = True
        slider._seeded_login_cookie_baseline = dict(expired_cookies)
        slider._pre_login_cookie_baseline = dict(expired_cookies)
        slider.last_verification_feedback = {}
        slider.current_trajectory_data = {
            "random_params": {"strategy": "learned_with_jitter"},
            "trajectory_points": [],
            "total_steps": 42,
            "distance": 312,
            "final_left_px": 312,
        }
        slider._merge_runtime_feedback = lambda *_a, **_kw: None
        slider._save_debug_snapshot = lambda *_a, **_kw: None
        slider._check_login_success_by_element = lambda _p: False
        slider._detect_special_captcha_block = lambda _p=None: None
        slider._wait_for_punish_slider_dom_ready_if_needed = lambda _p, block, _s="": block
        slider._recover_punish_slider_shell_if_possible = lambda _p, block, _s="": block
        slider._harden_password_slider_runtime = lambda *_a, **_kw: None
        slider._snapshot_context_cookies = lambda *_a, **_kw: dict(expired_cookies)
        slider.find_slider_elements = lambda *_a, **_kw: (_FakeElement(), _FakeElement(), _FakeElement())
        slider.calculate_slide_distance = lambda *_a, **_kw: 312
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_a, **_kw: True
        verify_calls = []
        slider.check_verification_success_fast = lambda _btn: (verify_calls.append(1) or True)

        saved_success = []
        slider._save_success_record = lambda data: saved_success.append(data)

        # 推进 time.time 使 10 秒轮询执行一轮后超时退出
        tick = {"val": 1000.0}

        def _advancing_time():
            tick["val"] += 6.0
            return tick["val"]

        with mock.patch("utils.xianyu_slider_stealth.time.time", side_effect=_advancing_time):
            result = slider.solve_slider(max_retries=1)

        self.assertFalse(result)
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(saved_success, [])
        self.assertEqual(
            slider.current_trajectory_data.get("verification_result", {}).get("note"),
            "cookie_not_refreshed_after_page_success",
        )

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_solve_slider_soft_success_skips_saving_learning_record(self, _mock_sleep):
        cookies = {
            "unb": "40888888",
            "cookie2": "old_cookie2",
        }
        page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={},
        )
        slider = XianyuSliderStealth.__new__(XianyuSliderStealth)
        slider.pure_user_id = "40888888"
        slider.page = page
        slider.context = None
        slider.enable_learning = True
        slider.headless = True
        slider.auto_slider_enabled = True
        slider.profile_id = "win_chrome_151_1536x864"
        slider.risk_trigger_scene = "token_refresh"
        slider._slider_refresh_mode = False
        slider._seeded_login_cookie_baseline = dict(cookies)
        slider._pre_login_cookie_baseline = dict(cookies)
        slider.last_verification_feedback = {}
        slider.current_trajectory_data = {
            "random_params": {"strategy": "standard"},
            "trajectory_points": [],
            "total_steps": 30,
            "distance": 300,
            "final_left_px": 300,
        }
        slider._merge_runtime_feedback = lambda *_a, **_kw: None
        slider._save_debug_snapshot = lambda *_a, **_kw: None
        slider._check_login_success_by_element = lambda _p: True
        slider._detect_special_captcha_block = lambda _p=None: None
        slider._wait_for_punish_slider_dom_ready_if_needed = lambda _p, block, _s="": block
        slider._recover_punish_slider_shell_if_possible = lambda _p, block, _s="": block
        slider._harden_password_slider_runtime = lambda *_a, **_kw: None
        slider._snapshot_context_cookies = lambda *_a, **_kw: dict(cookies)
        slider.find_slider_elements = lambda *_a, **_kw: (_FakeElement(), _FakeElement(), _FakeElement())
        slider.calculate_slide_distance = lambda *_a, **_kw: 300
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_a, **_kw: True

        def _container_missing(_btn):
            slider.last_verification_feedback = {
                "status": "success",
                "source": "container_missing",
                "message": "滑块容器已消失",
            }
            return True

        slider.check_verification_success_fast = _container_missing
        saved_success = []
        slider._save_success_record = lambda data: saved_success.append(data)

        tick = {"val": 1000.0}

        def _advancing_time():
            tick["val"] += 6.0
            return tick["val"]

        with mock.patch("utils.xianyu_slider_stealth.time.time", side_effect=_advancing_time):
            result = slider.solve_slider(max_retries=1)

        self.assertTrue(result)
        self.assertEqual(saved_success, [])

    def test_should_accept_soft_success_rejects_unchanged_seeded_cookies_and_login_form(self):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_cookie2",
        }
        page = _FakePage(
            title="聊天_闲鱼",
            url="https://www.goofish.com/im",
            selectors={},
        )
        slider = self._make_slider(page)
        slider.context = None
        slider._pre_login_cookie_baseline = dict(expired_cookies)
        slider.last_verification_feedback = {}

        allowed, _ = slider._should_accept_soft_success_without_cookie_refresh(expired_cookies, page)
        self.assertFalse(allowed)

        # 登录表单可见时即使反馈为 container_missing 也不接受软成功
        slider.last_verification_feedback = {"status": "success", "source": "container_missing"}
        slider._page_has_login_form = lambda _p: True
        allowed_with_form, _ = slider._should_accept_soft_success_without_cookie_refresh(
            {"unb": "40888888", "cookie2": "new_cookie2"},
            page,
        )
        self.assertFalse(allowed_with_form)

    def test_learning_history_filters_polluted_context_login_confirmed_records(self):
        slider = self._make_slider(_FakePage())
        slider.headless = True
        slider.profile_id = "win_chrome_147_1600x900"
        slider.risk_trigger_scene = "password_login"
        slider._use_headless_stable_profile = lambda: False

        polluted_context_record = self._make_success_record("polluted_context")
        polluted_context_record["verification_result"]["feedback"] = {
            "status": "success",
            "source": "context_login_confirmed",
            "message": "上下文登录状态已确认",
        }
        polluted_soft_record = self._make_success_record("polluted_soft")
        polluted_soft_record["verification_result"]["soft_success"] = True
        polluted_unconfirmed_record = self._make_success_record("polluted_unconfirmed")
        polluted_unconfirmed_record["verification_result"]["cookie_refresh_confirmed"] = False
        genuine_record = self._make_success_record("genuine_slider")
        genuine_record["verification_result"]["cookie_refresh_confirmed"] = True
        genuine_record["verification_result"]["feedback"] = {
            "status": "success",
            "source": "container_missing",
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            history_path = os.path.join(tmpdir, "40888888_success.json")
            with open(history_path, "w", encoding="utf-8") as handle:
                json.dump(
                    [
                        polluted_context_record,
                        polluted_soft_record,
                        polluted_unconfirmed_record,
                        genuine_record,
                    ],
                    handle,
                )
            slider.success_history_file = history_path
            history = slider._get_learning_history_with_fallback(reference_distance=258.0)

        self.assertEqual([r["user_id"] for r in history], ["genuine_slider"])

    def _build_e2e_password_login_env(self, expired_cookies):
        from utils.xianyu_slider_stealth import _PasswordLoginRuntime

        state = {
            "cookies": dict(expired_cookies),
            "submitted": False,
            "slider_visible": False,
            "logged_in_dom": False,
            "login_form_visible": True,
            "new_pages_created": 0,
            "clear_cookies_calls": 0,
        }

        class _InteractiveElement(_FakeElement):
            def __init__(self, *, on_click=None, on_fill=None, visible=True, text=""):
                super().__init__(visible=visible, text=text, on_click=on_click)
                self._on_fill = on_fill

            def fill(self, val):
                if self._on_fill:
                    self._on_fill(val)

            def evaluate(self, _expr):
                return True

            def inner_text(self):
                return self._text

            def press(self, _key):
                if self._on_click:
                    self._on_click()

        class _E2ELoginFrame:
            def __init__(self):
                self.url = "https://passport.goofish.com/mini_login.htm"
                self.filled = {}

            def query_selector(self, selector):
                if not state["login_form_visible"]:
                    return None
                if "tab" in selector:
                    return _InteractiveElement(text="密码登录")
                if "submit" in selector or "button" in selector:
                    return _InteractiveElement(
                        text="登录",
                        on_click=self._submit,
                    )
                if "login-id" in selector or "username" in selector or "text" in selector:
                    return _InteractiveElement(on_fill=lambda v: self.filled.__setitem__("account", v))
                if "password" in selector:
                    return _InteractiveElement(on_fill=lambda v: self.filled.__setitem__("password", v))
                return None

            def _submit(self):
                state["submitted"] = True
                state["slider_visible"] = True

            def content(self):
                if state["slider_visible"]:
                    return "验证失败，点击框体重试"
                return ""

            def text_content(self, _sel="body"):
                return self.content()

            def inner_text(self, _sel="body", timeout=None):
                return self.content()

        login_frame = _E2ELoginFrame()

        class _E2EPage:
            def __init__(self, *, is_probe=False):
                self.url = "https://www.goofish.com/im"
                self._is_probe = is_probe
                self.main_frame = self
                self.closed = False
                self.mouse = _FakeMouse()

            @property
            def frames(self):
                if self._is_probe:
                    return [self]
                return [self, login_frame] if state["login_form_visible"] else [self]

            def add_init_script(self, _script):
                return None

            def set_extra_http_headers(self, _headers):
                return None

            def goto(self, url, **_kwargs):
                self.url = url

            def title(self):
                return "聊天_闲鱼"

            def content(self):
                if not self._is_probe and state["slider_visible"]:
                    return "<div id='baxia-dialog-content'>验证失败，点击框体重试</div>"
                return "<html><body>goofish im</body></html>"

            def inner_text(self, _sel="body", timeout=None):
                if not self._is_probe and state["slider_visible"]:
                    return "验证失败，点击框体重试"
                return "聊天_闲鱼"

            def text_content(self, _sel="body"):
                return self.inner_text("body")

            def query_selector_all(self, selector):
                if selector == "iframe":
                    return [login_frame] if (not self._is_probe and state["login_form_visible"]) else []
                return []

            def query_selector(self, selector):
                if selector == ".rc-virtual-list-holder-inner":
                    return _InteractiveElement(visible=True) if state["logged_in_dom"] else None
                if not self._is_probe and state["slider_visible"] and selector in {
                    "#baxia-dialog-content",
                    "#nc_1_n1z",
                    ".nc-container",
                    ".nc_scale",
                    ".nc-wrapper",
                    "#nocaptcha",
                }:
                    return _FakeElement(visible=True)
                return None

            def evaluate(self, _expr):
                return None

            def close(self):
                self.closed = True

        main_page = _E2EPage(is_probe=False)

        class _E2EContext:
            def __init__(self):
                self.pages = [main_page]
                self.browser = None

            def on(self, _event, _handler):
                return None

            def add_cookies(self, items):
                for item in items:
                    if item.get("name"):
                        state["cookies"][item["name"]] = item.get("value", "")

            def clear_cookies(self):
                state["clear_cookies_calls"] += 1
                state["cookies"].clear()

            def cookies(self, *_args, **_kwargs):
                return [
                    {"name": k, "value": v, "domain": ".goofish.com", "path": "/"}
                    for k, v in state["cookies"].items()
                ]

            def new_page(self):
                state["new_pages_created"] += 1
                if state["new_pages_created"] == 1:
                    return main_page
                return _E2EPage(is_probe=True)

            def close(self):
                return None

        context = _E2EContext()

        class _E2EBrowser:
            def new_context(self, **_kwargs):
                return context

            def close(self):
                return None

        browser = _E2EBrowser()
        context.browser = browser

        class _E2EChromium:
            def launch(self, **_kwargs):
                return browser

        class _E2EPlaywright:
            chromium = _E2EChromium()

            def start(self):
                return self

            def stop(self):
                return None

        slider = XianyuSliderStealth(
            user_id="40888888",
            enable_learning=True,
            headless=True,
        )
        self.addCleanup(slider._release_concurrency_slot, "unit_test_cleanup")
        slider.browser_channel = "fixture"
        slider.executable_path = None
        slider.slider_max_retries = 3
        slider.initial_cookies = "; ".join(f"{k}={v}" for k, v in expired_cookies.items())
        slider._check_date_validity = lambda: True
        slider._apply_headless_network_fingerprint = lambda *_a, **_kw: None
        slider._install_stealth_init_script = lambda *_a, **_kw: None
        slider._extract_browser_pid = lambda *_a, **_kw: None
        slider._get_sync_playwright_factory = lambda: (lambda: _E2EPlaywright())
        slider._snapshot_context_cookies = lambda *_a, **_kw: dict(state["cookies"])
        slider._save_debug_snapshot = lambda *_a, **_kw: None
        slider._save_failure_record = lambda *_a, **_kw: None
        slider._should_abort_slider_retry_after_failure = lambda: (False, "")
        slider._harden_password_slider_runtime = lambda *_a, **_kw: None
        slider._detect_special_captcha_block = lambda _p=None: None
        slider._wait_for_punish_slider_dom_ready_if_needed = lambda _p, block, _s="": block
        slider._recover_punish_slider_shell_if_possible = lambda _p, block, _s="": block
        slider.find_slider_elements = lambda *_a, **_kw: (
            (_FakeElement(), _FakeElement(), _FakeElement()) if state["slider_visible"] else (None, None, None)
        )
        slider.calculate_slide_distance = lambda *_a, **_kw: 312
        slider.current_trajectory_data = {
            "random_params": {"strategy": "standard"},
            "trajectory_points": [],
            "total_steps": 30,
            "distance": 312,
            "final_left_px": 312,
        }
        slider.generate_human_trajectory = lambda distance, attempt=1: [(distance, 0, 0)]
        slider.simulate_slide = lambda *_a, **_kw: True
        slider._analyze_failure = lambda attempt, dist, data: {
            "attempt": attempt,
            "slide_distance": dist,
            "total_steps": data.get("total_steps", 0),
            "final_left_px": data.get("final_left_px", 0),
        }
        return slider, state, _PasswordLoginRuntime()

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_password_login_e2e_issue144_slider_failure_reports_real_slider_error(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_c2",
            "sgcookie": "expired_sg",
            "_m_h5_tk": "expired_tk",
            "_m_h5_tk_enc": "expired_enc",
            "t": "expired_t",
            "_tb_token_": "expired_tb",
        }
        slider, state, runtime = self._build_e2e_password_login_env(expired_cookies)

        risk_results = []
        slider._start_password_login_slider_risk_log = lambda **_kw: {"id": "risk-1"}
        slider._finish_password_login_slider_risk_log = lambda _log, **kw: risk_results.append(kw)
        saved_success = []
        slider._save_success_record = lambda data: saved_success.append(data)
        finalize_called = []
        slider._finalize_logged_in_cookies = lambda *a, **kw: (finalize_called.append(kw) or {})

        attempts = []

        def _always_fail_slider(_btn):
            attempts.append(len(attempts) + 1)
            slider.last_verification_feedback = {
                "status": "failure",
                "source": "keyword",
                "message": "验证失败，点击框体重试",
            }
            return False

        slider.check_verification_success_fast = _always_fail_slider

        result = slider._login_with_password_playwright(
            account="13800138000",
            password="secret",
            show_browser=False,
            notification_callback=None,
            force_clean_context=True,
            runtime=runtime,
        )

        self.assertIsNone(result)
        self.assertTrue(state["submitted"])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(saved_success, [])
        self.assertEqual(finalize_called, [])
        self.assertEqual(len(risk_results), 1)
        self.assertFalse(risk_results[0]["success"])
        self.assertIn("验证失败", slider.last_login_error)
        self.assertNotIn("havana_lgc2_77", slider.last_login_error)
        self.assertNotIn("完成后后", slider.last_login_error)

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_password_login_e2e_recovers_when_slider_succeeds_on_attempt_two(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_c2",
            "sgcookie": "expired_sg",
            "_m_h5_tk": "expired_tk",
            "_m_h5_tk_enc": "expired_enc",
            "t": "expired_t",
            "_tb_token_": "expired_tb",
        }
        slider, state, runtime = self._build_e2e_password_login_env(expired_cookies)

        risk_results = []
        slider._start_password_login_slider_risk_log = lambda **_kw: {"id": "risk-2"}
        slider._finish_password_login_slider_risk_log = lambda _log, **kw: risk_results.append(kw)
        saved_success = []
        slider._save_success_record = lambda data: saved_success.append(data)

        finalize_scenes = []

        def _fake_finalize(_ctx, _page, **kw):
            finalize_scenes.append(kw.get("scene"))
            return dict(state["cookies"])

        slider._finalize_logged_in_cookies = _fake_finalize

        attempts = []

        def _fail_first_then_succeed(_btn):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                slider.last_verification_feedback = {
                    "status": "failure",
                    "source": "keyword",
                    "message": "验证失败，点击框体重试",
                }
                return False
            # 第 2 次尝试真实滑块通过：滑块消失、登录表单关闭、服务端下发全新会话 Cookie
            state["slider_visible"] = False
            state["login_form_visible"] = False
            state["logged_in_dom"] = True
            state["cookies"].update({
                "cookie2": "fresh_c2",
                "sgcookie": "fresh_sg",
                "havana_lgc2_77": "fresh_havana",
                "x5sec": "fresh_x5sec",
            })
            slider.last_verification_feedback = {
                "status": "success",
                "source": "container_missing",
                "message": "滑块容器已消失",
            }
            return True

        slider.check_verification_success_fast = _fail_first_then_succeed

        result = slider._login_with_password_playwright(
            account="13800138000",
            password="secret",
            show_browser=False,
            notification_callback=None,
            force_clean_context=True,
            runtime=runtime,
        )

        self.assertIsNotNone(result)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result["havana_lgc2_77"], "fresh_havana")
        self.assertEqual(result["cookie2"], "fresh_c2")
        self.assertEqual(len(saved_success), 1)
        self.assertEqual(len(risk_results), 1)
        self.assertTrue(risk_results[0]["success"])
        self.assertEqual(finalize_scenes, ["密码登录完成"])

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_password_login_e2e_case3_seeded_half_logged_in_clears_and_reloads_form(self, _mock_sleep):
        expired_cookies = {
            "unb": "40888888",
            "cookie2": "expired_c2",
            "sgcookie": "expired_sg",
        }
        slider, state, runtime = self._build_e2e_password_login_env(expired_cookies)
        # 初始处于“半登录态”：0 个 iframe，且未渲染登录后的消息列表 DOM
        state["login_form_visible"] = False
        state["logged_in_dom"] = False

        orig_prepare = slider._prepare_login_page_after_cleanup

        def _prepare_and_reveal_form(*args, **kwargs):
            # 清理旧 Cookie 后，/im 正常拉起登录表单
            state["login_form_visible"] = True
            return orig_prepare(*args, **kwargs)

        slider._prepare_login_page_after_cleanup = _prepare_and_reveal_form
        slider._start_password_login_slider_risk_log = lambda **_kw: {"id": "risk-3"}
        slider._finish_password_login_slider_risk_log = lambda *_a, **_kw: None
        slider._save_success_record = lambda *_a, **_kw: None
        slider._finalize_logged_in_cookies = lambda _c, _p, **_kw: dict(state["cookies"])

        def _pass_slider(_btn):
            state["slider_visible"] = False
            state["login_form_visible"] = False
            state["logged_in_dom"] = True
            state["cookies"].update({
                "unb": "40888888",
                "cookie2": "fresh_after_cleanup",
                "havana_lgc2_77": "fresh_havana",
            })
            slider.last_verification_feedback = {"status": "success", "source": "container_missing"}
            return True

        slider.check_verification_success_fast = _pass_slider

        result = slider._login_with_password_playwright(
            account="13800138000",
            password="secret",
            show_browser=False,
            notification_callback=None,
            force_clean_context=True,
            runtime=runtime,
        )

        self.assertEqual(state["clear_cookies_calls"], 1)
        self.assertTrue(state["submitted"])
        self.assertIsNotNone(result)
        self.assertEqual(result["cookie2"], "fresh_after_cleanup")

    @mock.patch("utils.xianyu_slider_stealth.time.sleep", return_value=None)
    def test_check_verification_failure_scans_child_frames_without_cached_slider_frame(self, _mock_sleep):
        class _PunishChildFrame:
            def content(self):
                return "<div>验证失败，点击框体重试(error:child_frame)</div>"

            def query_selector(self, _sel):
                return None

        page = _FakePage(title="聊天_闲鱼", url="https://www.goofish.com/im")
        page.frames = [_PunishChildFrame()]
        slider = self._make_slider(page)
        slider._detected_slider_frame = None

        failed = slider.check_verification_failure()

        self.assertTrue(failed)
        self.assertEqual(slider.last_verification_feedback.get("status"), "failure")
        self.assertEqual(slider.last_verification_feedback.get("source"), "keyword")

if __name__ == "__main__":
    unittest.main()
