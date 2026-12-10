from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import app as app_module
from vercel_app.background_removal import remove_subject_background


DATABASE_ENVIRONMENT = (
    "NEON_DATABASE_URL", "POSTGRES_URL", "DATABASE_URL", "DATABASE_URL_POOLED",
)


def product_image_with_background() -> bytes:
    image = Image.new("RGB", (160, 120), (56, 87, 142))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 78, 82), fill=(224, 142, 87))
    draw.rectangle((108, 8, 158, 68), fill=(109, 74, 128))
    draw.rounded_rectangle((38, 25, 122, 102), radius=12, fill=(38, 112, 82))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def transparent_product_image() -> bytes:
    image = Image.new("RGBA", (160, 120), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((38, 25, 122, 102), radius=12, fill=(38, 112, 82, 255))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def transparent_product_with_white_halo() -> bytes:
    image = Image.new("RGBA", (160, 120), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle((36, 23, 124, 104), fill=(255, 255, 255, 128))
    draw.rectangle((40, 27, 120, 100), fill=(38, 112, 82, 255))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


class BackgroundRemovalTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        names = (
            "LOCAL_DATA_DIR", "ADMIN_USERNAME", "ADMIN_PASSWORD", "ADMIN_NAME",
            *DATABASE_ENVIRONMENT,
        )
        self.saved_environment = {name: os.environ.get(name) for name in names}
        for name in DATABASE_ENVIRONMENT:
            os.environ.pop(name, None)
        os.environ.update({
            "LOCAL_DATA_DIR": self.tempdir.name,
            "ADMIN_USERNAME": "cutout-admin",
            "ADMIN_PASSWORD": "cutout-password",
            "ADMIN_NAME": "抠图管理员",
        })
        self.admin = TestClient(app_module.app)
        response = self.admin.post("/api/auth/login", json={
            "username": "cutout-admin", "password": "cutout-password",
        })
        self.assertEqual(response.status_code, 200)
        self.provider_patch = patch("app.remove_subject_background")
        self.provider = self.provider_patch.start()
        self.provider.return_value = (
            transparent_product_image(),
            {"width": 160, "height": 120, "transparent_share": 0.65, "engine": "ai-subject-cutout-v1"},
            {"input_tokens": 120, "output_tokens": 80, "total_tokens": 200},
        )

    def tearDown(self):
        self.provider_patch.stop()
        self.admin.close()
        for name, value in self.saved_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.tempdir.cleanup()

    def upload(self, client: TestClient, name: str = "product.png"):
        return client.post(
            "/api/background-removal",
            files={"file": (name, product_image_with_background(), "image/png")},
        )

    def test_home_contains_subject_cutout_module(self):
        page = self.admin.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("主体抠图", page.text)
        self.assertIn("上传任意背景的图片", page.text)
        self.assertIn("AI 处理按实际调用计费", page.text)
        self.assertIn('id="background-file" type="file" accept="image/png,image/jpeg,image/webp" multiple', page.text)
        self.assertIn('id="background-folder"', page.text)
        self.assertIn("webkitdirectory", page.text)
        self.assertIn('class="tool-card tone-transparent" href="#background-removal"', page.text)
        self.assertIn('id="background-removal"', page.text)
        self.assertIn('id="background-file"', page.text)
        self.assertIn("仅自己可见", page.text)

    def test_creates_database_backed_png_with_transparency(self):
        response = self.upload(self.admin)
        self.assertEqual(response.status_code, 201, response.text)
        self.provider.assert_called_once()
        item = response.json()
        self.assertTrue(item["file_url"].endswith("/file"))

        png = self.admin.get(item["file_url"])
        self.assertEqual(png.status_code, 200)
        self.assertEqual(png.headers["content-type"], "image/png")
        self.assertEqual(png.headers["cache-control"], "private, no-store")
        with Image.open(io.BytesIO(png.content)) as image:
            self.assertEqual(image.mode, "RGBA")
            self.assertLess(image.getpixel((0, 0))[3], 10)
            self.assertGreater(image.getpixel((80, 60))[3], 245)

        listed = self.admin.get("/api/background-removal/items").json()["items"]
        self.assertEqual([entry["id"] for entry in listed], [item["id"]])

    def test_accounts_cannot_list_or_fetch_each_others_pngs(self):
        admin_item = self.upload(self.admin, "admin-product.png").json()
        created = self.admin.post("/api/admin/users", json={
            "username": "cutout-member",
            "name": "抠图成员",
            "password": "member-password",
            "role": "member",
            "features": [],
        })
        self.assertEqual(created.status_code, 201, created.text)

        member = TestClient(app_module.app)
        try:
            logged_in = member.post("/api/auth/login", json={
                "username": "cutout-member", "password": "member-password",
            })
            self.assertEqual(logged_in.status_code, 200)
            self.assertEqual(member.get("/api/background-removal/items").json()["items"], [])
            self.assertEqual(member.get(admin_item["file_url"]).status_code, 404)
            member_item = self.upload(member, "member-product.png").json()
            member_items = member.get("/api/background-removal/items").json()["items"]
            self.assertEqual([item["id"] for item in member_items], [member_item["id"]])
            self.assertEqual(self.admin.get(member_item["file_url"]).status_code, 404)
        finally:
            member.close()

        admin_items = self.admin.get("/api/background-removal/items").json()["items"]
        self.assertEqual([item["id"] for item in admin_items], [admin_item["id"]])

    def test_home_script_processes_batch_sequentially_and_downloads_zip(self):
        script = (
            os.path.join(os.path.dirname(__file__), "..", "frontend_dist", "assets", "home.js")
        )
        with open(script, encoding="utf-8") as source:
            content = source.read()
        self.assertIn("index < selectedBackgroundFiles.length", content)
        self.assertIn("prepareBackgroundUpload(file)", content)
        self.assertIn('createImageBitmap(file', content)
        self.assertNotIn("超过 4 MB，请压缩后重试", content)
        self.assertIn("buildStoredZip(files)", content)
        self.assertIn("fetch(item.file_url", content)
        self.assertIn("批量下载 ZIP", content)


class SubjectCutoutProcessorTests(unittest.TestCase):
    @patch("vercel_app.background_removal.generate_view")
    def test_requests_transparent_ai_edit_for_non_white_scene(self, generate_view_mock):
        generate_view_mock.return_value = (
            transparent_product_image(),
            {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        )
        png, metadata, usage = remove_subject_background(
            product_image_with_background(), "image/png", "gpt-image-test", "medium",
        )

        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(metadata["engine"], "ai-subject-cutout-v1")
        self.assertEqual(usage["total_tokens"], 30)
        args, kwargs = generate_view_mock.call_args
        self.assertIn("最主要、最完整的前景主体", args[1])
        self.assertIn("白边、灰边", args[1])
        self.assertEqual(kwargs["background"], "transparent")
        self.assertEqual(kwargs["size"], "1536x1024")

    @patch("vercel_app.background_removal.generate_view")
    def test_cleans_white_contamination_from_soft_subject_edge(self, generate_view_mock):
        generate_view_mock.return_value = (
            transparent_product_with_white_halo(),
            {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        )
        png, _, _ = remove_subject_background(
            product_image_with_background(), "image/png", "gpt-image-test", "medium",
        )
        with Image.open(io.BytesIO(png)) as image:
            edge = image.convert("RGBA").getpixel((38, 60))
        self.assertLess(max(edge[:3]), 230)
        self.assertGreater(edge[1], edge[0])
        self.assertEqual(edge[3], 128)


if __name__ == "__main__":
    unittest.main()
