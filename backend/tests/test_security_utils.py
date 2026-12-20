"""安全工具回归测试（不依赖 fastapi/pydantic，按仓库惯例用 importlib 单独加载）。

覆盖本轮修复的四类风险：
  - 路径穿越（task_id / 上传文件名 / 输出目录拼接）
  - SSRF（协议、凭据、私网、云元数据地址、主机白名单）
  - 可选令牌校验
  - 错误信息脱敏与密钥掩码
"""
import importlib.util
import os
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "utils" / "security.py"
spec = importlib.util.spec_from_file_location("security_under_test", MODULE_PATH)
if spec is None or spec.loader is None:
    raise ImportError("security module spec not found")
security = importlib.util.module_from_spec(spec)
spec.loader.exec_module(security)

is_safe_task_id = security.is_safe_task_id
require_task_id = security.require_task_id
safe_path = security.safe_path
safe_filename = security.safe_filename
assert_http_url = security.assert_http_url
UnsafeUrlError = security.UnsafeUrlError
mask_secret = security.mask_secret
public_error = security.public_error
token_matches = security.token_matches


VALID_UUID = "0f9b6c1e-2a4d-4c8e-9b7f-1d2e3f4a5b6c"


class TestTaskIdValidation(unittest.TestCase):
    def test_accepts_uuid(self):
        self.assertTrue(is_safe_task_id(VALID_UUID))
        self.assertEqual(require_task_id(VALID_UUID), VALID_UUID)

    def test_rejects_traversal_shapes(self):
        for bad in [
            "../../etc/passwd",
            "..\\..\\windows\\win.ini",
            VALID_UUID + "/../../x",
            "0f9b6c1e-2a4d-4c8e-9b7f",
            "",
            None,
            123,
        ]:
            with self.subTest(bad=bad):
                self.assertFalse(is_safe_task_id(bad))
                with self.assertRaises(ValueError):
                    require_task_id(bad)


class TestSafePath(unittest.TestCase):
    def test_keeps_path_inside_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = safe_path(tmp, "a.json")
            self.assertEqual(target.parent, pathlib.Path(tmp).resolve())

    def test_blocks_traversal_and_absolute(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ["../escape.json", "..\\escape.json", "/etc/passwd", "a/../../b.json"]:
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        safe_path(tmp, bad)


class TestSafeFilename(unittest.TestCase):
    def test_strips_directories_and_keeps_extension(self):
        self.assertEqual(safe_filename("../../etc/cat.mp4"), "cat.mp4")
        self.assertEqual(safe_filename("C:\\Windows\\evil.exe"), "evil.exe")
        self.assertEqual(safe_filename("a b;rm -rf.mp4"), "a_b_rm_-rf.mp4")

    def test_empty_falls_back(self):
        self.assertEqual(safe_filename("", "file"), "file")
        self.assertEqual(safe_filename(None, "file"), "file")


class TestUrlGuard(unittest.TestCase):
    def test_rejects_non_http_scheme(self):
        for url in ["file:///etc/passwd", "ftp://example.com/x", "javascript:alert(1)", ""]:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeUrlError):
                    assert_http_url(url)

    def test_rejects_credentials_in_url(self):
        with self.assertRaises(UnsafeUrlError):
            assert_http_url("http://user:pass@example.com/a")

    def test_blocks_cloud_metadata_ip(self):
        # 只做字面量 IP 判定，不依赖 DNS
        with self.assertRaises(UnsafeUrlError):
            assert_http_url("http://169.254.169.254/latest/meta-data/")

    def test_blocks_loopback_by_default_allows_when_private_allowed(self):
        with self.assertRaises(UnsafeUrlError):
            assert_http_url("http://127.0.0.1:8483/api/get_all_providers")
        # 本地 LLM（Ollama 等）场景需要放行回环
        self.assertEqual(
            assert_http_url("http://127.0.0.1:11434/v1", allow_private=True),
            "http://127.0.0.1:11434/v1",
        )
        # 元数据地址即使 allow_private=True 也必须拒绝
        with self.assertRaises(UnsafeUrlError):
            assert_http_url("http://169.254.169.254/", allow_private=True)

    def test_host_allowlist(self):
        allowed = ("hdslb.com", "ytimg.com")
        with self.assertRaises(UnsafeUrlError):
            assert_http_url("https://evil.example.com/i.jpg", allow_hosts=allowed)
        self.assertEqual(
            assert_http_url("https://i0.hdslb.com/bfs/a.jpg", allow_hosts=allowed),
            "https://i0.hdslb.com/bfs/a.jpg",
        )


class TestMaskAndError(unittest.TestCase):
    def test_mask_secret_hides_middle(self):
        masked = mask_secret("SESSDATA_abcdefghij", 3)
        self.assertTrue(masked.startswith("SES"))
        self.assertTrue(masked.endswith("hij"))
        self.assertIn("*", masked)
        self.assertNotIn("abcdefg", masked)
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("short"), "*****")

    def test_public_error_hides_paths_in_production(self):
        saved = os.environ.get("ENV")
        try:
            os.environ["ENV"] = "production"
            msg = public_error(FileNotFoundError("No such file: C:\\app\\secret.txt"), "操作失败")
            self.assertEqual(msg, "操作失败")
            # 业务可读文案依然透传
            self.assertEqual(public_error(ValueError("供应商名称已存在"), "操作失败"), "供应商名称已存在")
        finally:
            if saved is None:
                os.environ.pop("ENV", None)
            else:
                os.environ["ENV"] = saved


class TestTokenGate(unittest.TestCase):
    def test_no_token_configured_means_open(self):
        saved = os.environ.pop("BACKEND_TOKEN", None)
        try:
            self.assertTrue(token_matches(""))
            self.assertTrue(token_matches("anything"))
        finally:
            if saved is not None:
                os.environ["BACKEND_TOKEN"] = saved

    def test_token_required_when_configured(self):
        saved = os.environ.get("BACKEND_TOKEN")
        os.environ["BACKEND_TOKEN"] = "s3cret-token"
        try:
            self.assertTrue(token_matches("s3cret-token"))
            self.assertFalse(token_matches(""))
            self.assertFalse(token_matches("wrong"))
        finally:
            if saved is None:
                os.environ.pop("BACKEND_TOKEN", None)
            else:
                os.environ["BACKEND_TOKEN"] = saved


if __name__ == "__main__":
    unittest.main()
