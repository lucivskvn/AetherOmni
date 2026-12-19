"""Render-level pins for the strict style-src-elem contract.

The static inventory gate (verify_templates_and_assets) scans template source;
these probes verify the end-to-end rendered reality: no <style> element ever
reaches a rendered page, the extracted stylesheets are linked with cache
busting, and — critically — the Django admin surface stays free of style
elements across upgrades. Admin templates ship with Django itself, so a future
upgrade could silently reintroduce inline <style> blocks that the strict CSP
would then strip, degrading admin styling without any test failing. These pins
make that class visible at upgrade time rather than in production.
"""

import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class StyleInventoryRenderTests(TestCase):
    def test_login_render_has_no_style_elements(self):
        response = self.client.get("/login/", follow=True)
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<style", html)
        self.assertIn("pages/login.css", html)
        self.assertIn("base-turnstile.css", html)
        self.assertIn("base-skip-link.css", html)

    def test_register_and_forgot_render_clean(self):
        for path, css in [("/register/", "pages/register.css"), ("/forgot-password/", "pages/forgot_password.css")]:
            response = self.client.get(path, follow=True)
            html = response.content.decode()
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("<style", html)
            self.assertIn(css, html)

    def test_extracted_css_links_are_cache_busted(self):
        response = self.client.get("/login/", follow=True)
        html = response.content.decode()
        link = re.search(r'href="([^"]*pages/login\.css[^"]*)"', html)
        self.assertIsNotNone(link, "login.css link missing")
        self.assertIn("v=", link.group(1), "cache-busting version parameter missing")

    def test_skip_link_anchor_survives_extraction(self):
        response = self.client.get("/login/", follow=True)
        html = response.content.decode()
        self.assertIn('class="skip-to-main"', html)

    def test_admin_surface_has_no_style_elements(self):
        User = get_user_model()
        admin_user = User.objects.create_superuser("styleprobe", "styleprobe@test.com", "probe-pass-1")
        self.client.force_login(admin_user)
        for path in ["/admin/", "/admin/extractor/sourcedocument/", "/admin/auth/user/"]:
            response = self.client.get(path, follow=True)
            html = response.content.decode()
            self.assertEqual(response.status_code, 200)
            count = len(re.findall(r"<style", html))
            self.assertEqual(
                count,
                0,
                f"{path} renders {count} inline <style> element(s) — a Django upgrade reintroduced them; "
                "strict style-src-elem would strip admin styling in production",
            )


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class StyleAttributeRenderTests(TestCase):
    """Render-level pins for the style-src-attr 'none' contract.

    The static inventory gate scans template source; these probes verify the
    end-to-end rendered reality: no inline style attribute ever reaches a
    rendered page. The admin probe pins Django's own surface — a future
    upgrade could silently introduce attribute-carrying widgets whose styling
    the strict CSP would strip in production.
    """

    def assert_no_style_attributes(self, html, label):
        attrs = re.findall(r'\sstyle="', html)
        self.assertEqual(
            len(attrs),
            0,
            f"{label} renders {len(attrs)} inline style attribute(s) — "
            "a regression reintroduced them; strict style-src-attr strips them in production",
        )

    def test_login_render_has_no_style_attributes(self):
        response = self.client.get("/login/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assert_no_style_attributes(response.content.decode(), "login")

    def test_dashboard_render_has_no_style_attributes(self):
        User = get_user_model()
        user = User.objects.create_user("attrdash", "attrdash@test.com", "probe-pass-1")
        self.client.force_login(user)
        response = self.client.get("/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assert_no_style_attributes(response.content.decode(), "dashboard")

    def test_admin_surface_has_no_style_attributes(self):
        User = get_user_model()
        admin_user = User.objects.create_superuser("attrprobe2", "attrprobe2@test.com", "probe-pass-1")
        self.client.force_login(admin_user)
        for path in ["/admin/", "/admin/extractor/sourcedocument/", "/admin/auth/user/"]:
            response = self.client.get(path, follow=True)
            html = response.content.decode()
            self.assertEqual(response.status_code, 200)
            self.assert_no_style_attributes(html, path)
