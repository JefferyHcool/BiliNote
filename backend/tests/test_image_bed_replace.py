"""图床替换逻辑的离线测试：不触网，用假的上传器验证地址替换行为。"""
import importlib.util
import os
import pathlib
import tempfile
import unittest
from unittest import mock

# export.py 在模块加载时就读 IMAGE_BASE_URL，测试环境没有 .env，先给默认值
os.environ.setdefault("IMAGE_BASE_URL", "static/screenshots")
os.environ.setdefault("DATA_DIR", "data")

ROOT = pathlib.Path(__file__).resolve().parents[1]

# export.py 顶层会 import markdown_pdf 等重依赖，隔离加载避免测试环境缺包
spec = importlib.util.spec_from_file_location(
    "export_under_test", ROOT / "app" / "utils" / "export.py"
)
export_mod = importlib.util.module_from_spec(spec)
with mock.patch.dict("sys.modules", {"markdown_pdf": mock.MagicMock(), "dotenv": mock.MagicMock()}):
    spec.loader.exec_module(export_mod)


class FakeBed:
    def __init__(self, fail=False):
        self.fail = fail
        self.uploaded = []

    def upload(self, local_path):
        self.uploaded.append(local_path)
        if self.fail:
            return None
        name = os.path.basename(local_path)
        return f"https://raw.githubusercontent.com/me/imgbed/main/bilinote/{name}"


class TestImageBedReplace(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.img = os.path.join(self._tmp.name, "shot.jpg")
        with open(self.img, "wb") as f:
            f.write(b"\xff\xd8fakejpeg")
        self.utils = export_mod.ExportUtils()

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, content, bed):
        with mock.patch.object(export_mod, "ImageBedConfigManager", create=True), \
             mock.patch("app.services.image_bed.ImageBedConfigManager") as mgr, \
             mock.patch("app.services.image_bed.GitHubImageBed", return_value=bed):
            mgr.return_value.is_ready.return_value = True
            return self.utils.replace_local_images_with_imagebed(content)

    def test_local_image_replaced_with_raw_url(self):
        content = f"开头\n![]({self.img})\n结尾"
        result = self._run(content, FakeBed())
        self.assertIn("https://raw.githubusercontent.com/me/imgbed/main/bilinote/shot.jpg", result)
        self.assertNotIn(self.img, result)
        self.assertIn("开头", result)
        self.assertIn("结尾", result)

    def test_same_image_uploaded_once(self):
        bed = FakeBed()
        content = f"![]({self.img})\n![]({self.img})"
        self._run(content, bed)
        self.assertEqual(len(bed.uploaded), 1)

    def test_remote_url_untouched(self):
        content = "![](https://example.com/a.jpg)"
        bed = FakeBed()
        result = self._run(content, bed)
        self.assertEqual(result, content)
        self.assertEqual(bed.uploaded, [])

    def test_upload_failure_keeps_original(self):
        content = f"![]({self.img})"
        result = self._run(content, FakeBed(fail=True))
        self.assertEqual(result, content)

    def test_unconfigured_keeps_original(self):
        content = f"![]({self.img})"
        with mock.patch("app.services.image_bed.ImageBedConfigManager") as mgr:
            mgr.return_value.is_ready.return_value = False
            result = self.utils.replace_local_images_with_imagebed(content)
        self.assertEqual(result, content)


if __name__ == "__main__":
    unittest.main()
