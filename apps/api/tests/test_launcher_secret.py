"""回归锁定：令牌签名密钥不能被 .env 里的常量覆盖。

事故现场（2026-11-09 13:56）：`.env` 里写着 `SCILOOP_TOKEN_SECRET=dev-only-not-a-real-secret`，
`configure_env` 用 `os.environ.setdefault` 写持久化密钥 → setdefault 命中 .env 的值直接跳过，
服务端改用公开常量验签。于是：

* 换版本/换 .env 之前签发的 token 全部 401（UI 报「登录凭证无效或已过期」且点重试无效）；
* 任何人都能用公开常量伪造 token。

现在规则：进程环境显式注入 > 数据目录里持久化的 token.secret > （不会用到 .env 里的值）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402

_ENV_KEYS = (
    "SCILOOP_TOKEN_SECRET",
    "SCILOOP_ENV",
    "SCILOOP_DB_DSN",
    "SCILOOP_DATA_DIR",
    "SCILOOP_ALLOW_DEV_LOGIN",
    "SCILOOP_ORCHESTRATOR",
    "SCILOOP_DEMO_EXECUTOR",
    "SCILOOP_STREAM_MAXLEN",
)


class TokenSecretPrecedenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.tmp.name)
        self._saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self._orig_dotenv = launcher._load_dotenv_file

    def tearDown(self):
        launcher._load_dotenv_file = self._orig_dotenv
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _patch_dotenv(self, secret: str | None) -> None:
        def fake() -> None:
            if secret is not None:
                # _load_dotenv_file 只补缺失项，等价于「.env 里有这行且进程环境没有」
                os.environ.setdefault("SCILOOP_TOKEN_SECRET", secret)
            os.environ.setdefault("SCILOOP_ENV", "dev")

        launcher._load_dotenv_file = fake

    def test_env_file_secret_does_not_win(self):
        self._patch_dotenv("dev-only-not-a-real-secret")
        launcher.configure_env(self.data_dir)

        persisted = (self.data_dir / "token.secret").read_text(encoding="utf-8").strip()
        self.assertTrue(persisted)
        self.assertEqual(os.environ["SCILOOP_TOKEN_SECRET"], persisted)
        self.assertNotEqual(os.environ["SCILOOP_TOKEN_SECRET"], "dev-only-not-a-real-secret")

    def test_external_secret_still_wins(self):
        self._patch_dotenv("from-dotenv")
        os.environ["SCILOOP_TOKEN_SECRET"] = "external-secret"
        launcher.configure_env(self.data_dir)
        self.assertEqual(os.environ["SCILOOP_TOKEN_SECRET"], "external-secret")

    def test_secret_is_stable_across_restarts(self):
        self._patch_dotenv(None)
        launcher.configure_env(self.data_dir)
        first = os.environ["SCILOOP_TOKEN_SECRET"]
        os.environ.pop("SCILOOP_TOKEN_SECRET", None)
        launcher.configure_env(self.data_dir)
        self.assertEqual(os.environ["SCILOOP_TOKEN_SECRET"], first, "重启后旧 token 必须仍然有效")


class UiPortPersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        self.assertIsNone(launcher.read_ui_port(self.data_dir))
        launcher.write_ui_port(self.data_dir, 12345)
        self.assertEqual(launcher.read_ui_port(self.data_dir), 12345)

    def test_garbage_port_file_is_ignored(self):
        (self.data_dir / "ui.port").write_text("not-a-port", encoding="utf-8")
        self.assertIsNone(launcher.read_ui_port(self.data_dir))
        (self.data_dir / "ui.port").write_text("70000", encoding="utf-8")
        self.assertIsNone(launcher.read_ui_port(self.data_dir))


class DevLoginBindingTest(unittest.TestCase):
    """免密开发登录只在环回地址上开。

    桌面版是单人本地应用；一旦有人 `--host 0.0.0.0` 把它分享到局域网，
    免密登录就等于把数据目录对外开放。这条边界不能靠「默认值恰好安全」。
    """

    _KEYS = ("SCILOOP_ALLOW_DEV_LOGIN", "SCILOOP_ENV", "SCILOOP_DATA_DIR",
             "SCILOOP_DB_DSN", "SCILOOP_TOKEN_SECRET", "SCILOOP_ORCHESTRATOR",
             "SCILOOP_DEMO_EXECUTOR", "SCILOOP_STREAM_MAXLEN")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.tmp.name)
        self._saved = {k: os.environ.get(k) for k in self._KEYS}
        for key in self._KEYS:
            os.environ.pop(key, None)
        self._orig_dotenv = launcher._load_dotenv_file
        launcher._load_dotenv_file = lambda: None

    def tearDown(self):
        launcher._load_dotenv_file = self._orig_dotenv
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def test_loopback_enables_dev_login(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            os.environ.pop("SCILOOP_ALLOW_DEV_LOGIN", None)
            self.assertTrue(launcher._is_loopback(host))
            launcher.configure_env(self.data_dir, host)
            self.assertEqual(os.environ.get("SCILOOP_ALLOW_DEV_LOGIN"), "1", host)

    def test_remote_binding_disables_dev_login(self):
        os.environ["SCILOOP_ALLOW_DEV_LOGIN"] = "1"     # 模拟上一个进程留下的值
        launcher.configure_env(self.data_dir, "0.0.0.0")
        self.assertNotIn("SCILOOP_ALLOW_DEV_LOGIN", os.environ)
        self.assertFalse(launcher._is_loopback("0.0.0.0"))

    def test_remote_binding_keeps_persisted_secret(self):
        """关掉免密登录不等于关掉安全：token.secret 仍要落到数据目录。"""
        launcher.configure_env(self.data_dir, "0.0.0.0")
        persisted = (self.data_dir / "token.secret").read_text(encoding="utf-8").strip()
        self.assertTrue(persisted)
        self.assertEqual(os.environ["SCILOOP_TOKEN_SECRET"], persisted)


if __name__ == "__main__":
    unittest.main()
