"""P0 安全加固回归测试（容器/VNC/Cookie隔离/路径围栏/IDOR/XSS/敏感日志）。"""

from pathlib import Path
import subprocess
import unittest


class ContainerSecurityConfigTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_entrypoint_hardens_permissions_and_requires_vnc_password(self):
        entrypoint = (self.repo_root / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotIn("chmod 777", entrypoint)
        self.assertIn("chmod 750", entrypoint)
        self.assertIn("VNC_PASSWORD", entrypoint)
        self.assertIn("-rfbauth", entrypoint)
        # 无密码模式不得再作为默认参数直接拼接在 x11vnc 命令里
        self.assertNotIn("-rfbport 5900 -nopw", entrypoint)

        syntax = subprocess.run(
            ["bash", "-n", str(self.repo_root / "entrypoint.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_compose_files_disable_default_vnc_and_dev_bind_mount(self):
        for filename in ("docker-compose.yml", "docker-compose-cn.yml"):
            content = (self.repo_root / filename).read_text(encoding="utf-8")
            active_lines = [
                line.strip()
                for line in content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            self.assertNotIn("- ENABLE_VNC=true", active_lines, f"{filename} 不应默认开启 VNC")
            self.assertNotIn('- "5900:5900"', active_lines, f"{filename} 不应默认公网暴露 5900")
            self.assertNotIn('- "6080:6080"', active_lines, f"{filename} 不应默认公网暴露 6080")
            self.assertNotIn("- .:/app:rw", active_lines, f"{filename} 不应默认挂载整个宿主机源码目录")
            self.assertNotIn("default-secret-key", content, f"{filename} 不应残留无用默认密钥")


if __name__ == "__main__":
    unittest.main()
