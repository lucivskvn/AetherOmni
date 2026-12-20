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

    def test_no_remote_font_hosts_or_remote_css_imports(self):
        # Regression pin for the font self-hosting migration: fonts are
        # vendored under static/vendor/fonts/ exactly so visitor IPs never
        # leak to a third-party font host and rendering carries no external
        # availability dependency. A remote @import in any stylesheet — or a
        # font-host reference in any template — reintroduces both couplings
        # and would additionally be CSP-blocked, so it must fail here first.
        offenders = []
        font_hosts = ("fonts.googleapis.com", "fonts.gstatic.com")
        # Both CSS import forms: url(...) with optional quotes AND the bare
        # quoted-string form (@import "https://..." is valid CSS). The
        # vendored fonts.css is deliberately IN scope: its url() targets are
        # local filenames, so any remote reference inside it is exactly the
        # regression this gate exists to catch (CodeRabbit #533).
        remote_import = re.compile(r"@import\s+(?:url\(\s*)?['\"]?https?://", re.IGNORECASE)
        css_files = list(self.static_dir.rglob("*.css"))
        for path in self.html_files + css_files:
            content = path.read_text(encoding="utf-8")
            for host in font_hosts:
                if host in content:
                    offenders.append(f"{path.name} -> {host}")
            if remote_import.search(content):
                offenders.append(f"{path.name} -> remote @import")
        self.assertEqual(offenders, [], f"Remote font/render coupling reintroduced: {offenders}")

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


class VendoredScriptIntegrityTestCase(TestCase):
    """The vendored runtime libraries must stay byte-identical to the upstream
    artifacts verified against their former SRI hashes — a silent substitution
    of a vendored file would defeat the strict-CSP purpose of vendoring. The
    chart.umd.js and lucide.min.js bytes differ from upstream only by the
    stripped trailing sourcemap comment (a devtools-only hint whose missing
    .map target breaks collectstatic post-processing); executable bytes are
    untouched and the digests below pin the stripped forms."""

    VENDOR_DIGESTS = {
        "lucide.min.js": "8bcbaa5d17a9ae2de5852caf52615f368149d07bfa71c3620131b8f781493091",
        "chart.umd.js": "0ee28337f25838a7a5d6b1e8b2b02279ab10e80e17c217a99893a7a717f2ba05",
        "supabase.js": "ec004176d101aec77aeef266aa1c94411287fe2039c65ea5f6c72f5e14b3847d",
    }

    def test_vendored_files_match_upstream_digests(self):
        import hashlib
        from pathlib import Path

        vendor_dir = Path(__file__).resolve().parents[3] / "static" / "vendor"
        for filename, expected in self.VENDOR_DIGESTS.items():
            path = vendor_dir / filename
            with self.subTest(file=filename):
                self.assertTrue(path.exists(), f"missing vendored file: {filename}")
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                self.assertEqual(digest, expected, f"vendored {filename} drifted from verified upstream bytes")

    def test_curation_panes_nest_inside_workspace_grid(self):
        """The curation editor/preview panes must parse inside #curation-workspace-grid.
        Both panes are <section> elements; closing them with </div> makes HTML
        parsing force-pop the grid itself at the first mismatch, placing the
        preview pane outside it — silently breaking the two-pane layout and any
        grid-scoped behavior such as the fullscreen curation toggle."""
        import html.parser

        void_elements = {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "source",
            "track",
            "wbr",
        }

        class NestingProbe(html.parser.HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.stack = []
                self.preview_inside_grid = None
                self.mismatches = []

            def handle_starttag(self, tag, attrs):
                if tag in void_elements:
                    return
                self.stack.append((tag, dict(attrs)))

            def handle_endtag(self, tag):
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        force_popped = [t for t, _ in self.stack[i + 1 :]]
                        if force_popped:
                            self.mismatches.append(f"</{tag}> force-popped unclosed: {force_popped}")
                        del self.stack[i:]
                        return
                self.mismatches.append(f"orphan end tag </{tag}>")

            def handle_startendtag(self, tag, attrs):
                pass

            def handle_data(self, data):
                pass

        class PreviewProbe(NestingProbe):
            def handle_starttag(self, tag, attrs):
                if tag not in void_elements:
                    d = dict(attrs)
                    if d.get("id") == "html-preview":
                        self.preview_inside_grid = any(a.get("id") == "curation-workspace-grid" for _, a in self.stack)
                super().handle_starttag(tag, attrs)

        raw = (Path(settings.BASE_DIR) / "extractor" / "templates" / "extractor" / "document_detail.html").read_text(
            encoding="utf-8"
        )
        approx = re.sub(r"\{%.*?%\}", "", raw, flags=re.S)
        approx = re.sub(r"\{\{.*?\}\}", "", approx, flags=re.S)
        probe = PreviewProbe()
        probe.feed(approx)
        probe.close()
        self.assertEqual(probe.mismatches, [], f"document_detail.html tag misnesting: {probe.mismatches}")
        self.assertTrue(
            probe.preview_inside_grid,
            "#html-preview must parse inside #curation-workspace-grid",
        )

    def test_base_template_loads_vendor_scripts_same_origin(self):
        from pathlib import Path

        base = (Path(__file__).resolve().parents[3] / "extractor" / "templates" / "extractor" / "base.html").read_text()
        for public_cdn in ("unpkg.com", "cdnjs.cloudflare.com", "cdn.jsdelivr.net"):
            self.assertNotIn(public_cdn, base)
        for vendored in ("vendor/lucide.min.js", "vendor/chart.umd.js", "vendor/supabase.js"):
            self.assertIn(vendored, base)


class ErrorPageCompletenessTestCase(TestCase):
    """Django's default error handlers render 404.html/500.html from template
    roots. Both templates must exist — without them, error responses fall back
    to bare server-default pages inconsistent with the product design — and
    must render with an empty context, because the 500 handler deliberately
    renders without request context (the failure being reported may involve
    the very infrastructure context processors depend on)."""

    def test_error_templates_exist_at_template_root(self):
        from pathlib import Path

        templates_dir = Path(settings.BASE_DIR) / "extractor" / "templates"
        for name in ("403.html", "404.html", "500.html"):
            with self.subTest(template=name):
                self.assertTrue((templates_dir / name).exists(), f"missing error template: {name}")

    def test_error_templates_render_with_empty_context(self):
        for name in ("404.html", "500.html"):
            with self.subTest(template=name):
                html = get_template(name).render({})
                self.assertIn("error-card", html)
                self.assertIn("error-title", html)

    def test_error_templates_carry_no_inline_style_attributes(self):
        # style-src-attr 'none' blocks every inline style attribute; error
        # pages must size icons through the ic-* utility classes instead.
        from pathlib import Path

        templates_dir = Path(settings.BASE_DIR) / "extractor" / "templates"
        for name in ("403.html", "404.html", "500.html"):
            with self.subTest(template=name):
                content = (templates_dir / name).read_text(encoding="utf-8")
                self.assertNotIn('style="', content)

    def test_unknown_path_renders_custom_404_end_to_end(self):
        # Django's default page_not_found handler resolves 404.html from the
        # template root; this pins the wiring, not just template existence.
        from django.test import override_settings

        with override_settings(ALLOWED_HOSTS=["testserver"]):
            response = self.client.get("/definitely-not-a-real-path-xyz/")
        self.assertEqual(response.status_code, 404)
        body = response.content.decode()
        self.assertIn("error-card", body)
        self.assertIn("404 - Page Not Found", body)
