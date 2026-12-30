"""P1 高危安全加固与依赖 CVE 清理回归测试。"""

from pathlib import Path
import unittest


class DependencyBaselineAndDeadDepTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_requirements_raises_cve_floors_and_removes_dead_unmaintained_packages(self):
        req_text = (self.repo_root / "requirements.txt").read_text(encoding="utf-8")
        active = {
            line.split("#", 1)[0].strip()
            for line in req_text.splitlines()
            if line.split("#", 1)[0].strip()
        }
        # 已移除停更死依赖
        for removed in ("PyJWT", "passlib", "PyExecJS"):
            self.assertFalse(
                any(item.lower().startswith(removed.lower()) for item in active),
                f"requirements.txt 不应保留未使用/停更依赖: {removed}",
            )

        # CVE 安全下界到位
        expected_constraints = (
            "fastapi>=0.170.0",
            "starlette>=1.6.0",
            "h11>=0.16.0",
            "requests>=2.32.4",
            "urllib3>=2.7.0,<3",
            "PyYAML>=6.0.5",
            "python-multipart>=0.0.31",
            "lxml>=6.1.1",
            "cryptography>=49.0.0",
        )
        for constraint in expected_constraints:
            self.assertIn(constraint, active, f"requirements.txt 缺少安全下界约束: {constraint}")

    def test_xianyu_utils_is_pure_python_without_execjs(self):
        src = (self.repo_root / "utils" / "xianyu_utils.py").read_text(encoding="utf-8")
        self.assertNotIn("import execjs", src)
        from utils.xianyu_utils import generate_sign, trans_cookies

        self.assertEqual(trans_cookies("a=1; b=2"), {"a": "1", "b": "2"})
        self.assertEqual(len(generate_sign("1700000000000", "tok", "{}")), 32)


if __name__ == "__main__":
    unittest.main()
