from __future__ import annotations

import io
import os
import tempfile
import unittest

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import app as app_module


DATABASE_ENVIRONMENT = (
    "NEON_DATABASE_URL", "POSTGRES_URL", "DATABASE_URL", "DATABASE_URL_POOLED",
)


def white_product_image() -> bytes:
    image = Image.new("RGB", (160, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((38, 25, 122, 102), radius=12, fill=(38, 112, 82))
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

    def tearDown(self):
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
            files={"file": (name, white_product_image(), "image/png")},
        )

    def test_home_contains_white_background_module(self):
        page = self.admin.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("白底转透明 PNG", page.text)
        self.assertIn('class="tool-card tone-transparent" href="#background-removal"', page.text)
        self.assertIn('id="background-removal"', page.text)
        self.assertIn('id="background-file"', page.text)
        self.assertIn("仅自己可见", page.text)

    def test_creates_database_backed_png_with_transparency(self):
        response = self.upload(self.admin)
        self.assertEqual(response.status_code, 201, response.text)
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


if __name__ == "__main__":
    unittest.main()
