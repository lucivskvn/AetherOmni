import os
import re
from pathlib import Path

from django.conf import settings
from django.template.loader import get_template
from django.test import TestCase
from django.urls import get_resolver

STATIC_PATTERN = re.compile(r"{%\s*static\s+['\"]([^'\"]+)['\"]\s*(?:as\s+\w+)?\s*%}")
URL_PATTERN = re.compile(r"{%\s*url\s+['\"]([^'\"]+)['\"]")
EXTERNAL_SCRIPT_PATTERN = re.compile(r"<script[^>]+src=[\"'](https?://[^\"']+)[\"'][^>]*>", re.IGNORECASE)


class TemplateIntegrityTestCase(TestCase):
    """Automated QA Gate for Django templates, static assets, and URL route integrity."""

    def setUp(self):
        self.templates_dir = Path(settings.BASE_DIR) / "extractor" / "templates"
        self.static_dir = Path(settings.BASE_DIR) / "static"
        self.html_files = []
        for root, _, files in os.walk(self.templates_dir):
            for file in files:
                if file.endswith(".html"):
                    self.html_files.append(Path(root) / file)

    def test_static_asset_references_exist(self):
        """Ensure every {% static 'path' %} referenced in templates actually exists."""
        missing = []
        for path in self.html_files:
            content = path.read_text(encoding="utf-8")
            for match in STATIC_PATTERN.finditer(content):
                asset_path = match.group(1).split("?")[0]
                expected_file = self.static_dir / asset_path
                if not expected_file.exists():
                    missing.append(f"{path.name} -> {asset_path}")
        self.assertEqual(missing, [], f"Missing referenced static assets: {missing}")

    def test_template_url_routes_are_valid(self):
        """Ensure every {% url 'name' %} in templates maps to a registered Django URL."""
        resolver = get_resolver()
        registered_url_names = set(resolver.reverse_dict.keys())
        invalid_urls = []
        for path in self.html_files:
            content = path.read_text(encoding="utf-8")
            for match in URL_PATTERN.finditer(content):
                url_name = match.group(1)
                if url_name not in registered_url_names:
                    invalid_urls.append(f"{path.name} -> {url_name}")
        self.assertEqual(invalid_urls, [], f"Invalid URL names referenced in templates: {invalid_urls}")

    def test_external_scripts_have_sri_integrity(self):
        """Ensure external scripts use Subresource Integrity hashes."""
        allowed_unhashed = ("challenges.cloudflare.com/turnstile",)
        missing_sri = []
        for path in self.html_files:
            content = path.read_text(encoding="utf-8")
            for match in EXTERNAL_SCRIPT_PATTERN.finditer(content):
                tag = match.group(0)
                src = match.group(1)
                if any(allowed in src for allowed in allowed_unhashed):
                    continue
                if "integrity=" not in tag:
                    missing_sri.append(f"{path.name} -> {src}")
        self.assertEqual(missing_sri, [], f"External scripts missing SRI integrity: {missing_sri}")

    def test_templates_compile_and_render_without_syntax_errors(self):
        """Ensure all templates compile cleanly through the Django template engine."""
        for path in self.html_files:
            rel_name = str(path.relative_to(self.templates_dir))
            template = get_template(rel_name)
            self.assertIsNotNone(template)

    def test_script_with_data_src_is_not_matched_as_external_src(self):
        """Ensure data-src is not falsely recognized as an executable external script src."""
        from scripts.checks.verify_templates_and_assets import SRC_ATTR_PATTERN

        attrs = 'data-src="https://cdn.example.com/untrusted.js"'
        match = SRC_ATTR_PATTERN.search(attrs)
        self.assertIsNone(match, "data-src attribute should not match external script src pattern")

    def test_script_block_strip_tolerates_whitespace_end_tags(self):
        """HTML5 end tags with trailing whitespace must still strip the script block."""
        from scripts.checks.verify_templates_and_assets import INLINE_HANDLER_PATTERN, strip_script_blocks

        for end_tag in ("</script>", "</script >", "</script\t>", "</SCRIPT >"):
            content = f"<script>var x = 1;{end_tag}<div>clean</div>"
            stripped = strip_script_blocks(content)
            self.assertNotIn("var x", stripped, f"script block not stripped for end tag {end_tag!r}")
            self.assertIn("<div>clean</div>", stripped)

        multi = "<script>a</script>mid<script>b</script >end"
        self.assertEqual(strip_script_blocks(multi), "midend")

        unterminated = "<script>never closed"
        self.assertEqual(strip_script_blocks(unterminated), unterminated)

        unstripped = '<script src="x"></scriptx><div onclick="evil()">x</div>'
        self.assertIsNotNone(
            INLINE_HANDLER_PATTERN.search(strip_script_blocks(unstripped)),
            "inline handler after a non-script end tag must remain visible to the scan",
        )

    def test_service_unavailable_icon_uses_high_contrast_dark_surface(self):
        # The pin follows the code, not the template shell: the style-element
        # extraction moved these rules into the static stylesheet — the
        # accessibility contract (high-contrast icon surface) is unchanged.
        content = (self.static_dir / "css" / "pages" / "error503.css").read_text(encoding="utf-8")
        icon_block = re.search(r"\.error-icon-wrapper\s*\{(?P<body>.*?)\}", content, re.DOTALL)
        self.assertIsNotNone(icon_block)
        self.assertIn("background-color: #172033;", icon_block.group("body"))
        self.assertIn("color: #fde68a;", icon_block.group("body"))

    def test_recovery_token_is_not_persisted_in_web_storage(self):
        for name in ("extractor/login.html", "extractor/reset_password_confirm.html"):
            content = (self.templates_dir / name).read_text(encoding="utf-8")
            self.assertNotIn("sessionStorage", content)
            self.assertNotIn("localStorage", content)

    def test_fsrs_rating_mutations_are_serialized_per_item(self):
        # The quiz runner's behavior lives in the extracted static module;
        # the serialization pin follows the code, not the template shell.
        content = (self.static_dir / "js" / "quiz_runner.js").read_text(encoding="utf-8")
        self.assertIn("let ratingRequestInFlight = false;", content)
        self.assertIn("if (!rateUrl || !sessionId || ratingRequestInFlight) return;", content)
        self.assertIn("ratingBtns.forEach((b) => { b.disabled = true; });", content)
        self.assertIn("ratingBtns.forEach((b) => { b.disabled = false; });", content)
