"""Regression tests for canonical, non-duplicated repository guidance."""

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]


def read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


class GuidanceDeduplicationTestCase(SimpleTestCase):
    def test_scanner_setup_is_single_canonical_reference(self):
        scanner_doc = read("docs/scanner_setup.md")
        self.assertIn("SonarCloud connection and analysis scope", scanner_doc)
        self.assertIn("Semgrep", scanner_doc)
        self.assertIn("Desloppify", scanner_doc)
        for relative_path in (
            "README.md",
            "docs/gcp_deployment_guide.md",
            ".agents/skills/aetheromni-delivery/SKILL.md",
        ):
            self.assertIn("scanner_setup.md", read(relative_path), relative_path)

    def test_sonarcloud_file_contract_is_not_mirrored_in_guidance(self):
        for relative_path in (
            "AGENTS.md",
            "README.md",
            "docs/gcp_deployment_guide.md",
            ".agents/skills/aetheromni-delivery/SKILL.md",
        ):
            self.assertNotIn(".sonarcloud.properties", read(relative_path), relative_path)

    def test_sonarcloud_project_key_is_not_mirrored_in_guidance(self):
        for relative_path in (
            "AGENTS.md",
            "README.md",
            "docs/gcp_deployment_guide.md",
            ".agents/skills/aetheromni-delivery/SKILL.md",
        ):
            text = read(relative_path)
            if relative_path == "README.md":
                text = "\n".join(
                    line
                    for line in text.splitlines()
                    if "sonarcloud.io/api/project_badges" not in line and "sonarcloud.io/summary" not in line
                )
            self.assertNotIn("lucivskvn_AetherOmni", text, relative_path)

    def test_cloud_tasks_authentication_contract_is_not_mirrored(self):
        phrase = "Pulumi provisions a dedicated task invoker with worker-scoped invocation"
        locations = [
            relative_path
            for relative_path in ("AGENTS.md", "README.md", "docs/gcp_deployment_guide.md")
            if phrase in read(relative_path)
        ]
        self.assertEqual(locations, ["docs/gcp_deployment_guide.md"])

    def test_orphan_duplicate_agent_context_is_removed(self):
        self.assertFalse((ROOT / "docs" / "Agent_Context.md").exists())

    def test_removed_duplicate_guidance_files_stay_removed(self):
        for relative_path in (
            ".cursorrules",
            ".github/copilot-instructions.md",
            ".github/instructions/sonarqube_mcp.instructions.md",
            ".agents/skills/aetheromni-delivery/agents/openai.yaml",
        ):
            self.assertFalse((ROOT / relative_path).exists(), relative_path)
        self.assertNotIn(
            "sonarqube_mcp.instructions.md",
            read(".agents/skills/aetheromni-delivery/SKILL.md"),
        )

    def test_desloppify_scorecard_path_is_explicit_in_guidance(self):
        invocation = "desloppify scan --badge-path docs/scorecard.png"
        for relative_path in (
            "AGENTS.md",
            ".agents/skills/desloppify/SKILL.md",
            "docs/scanner_setup.md",
        ):
            self.assertIn(invocation, read(relative_path), relative_path)

    def test_legacy_verification_shim_is_frozen_and_not_promoted(self):
        self.assertTrue((ROOT / "scripts" / "verify-pipeline.sh").exists())
        self.assertIn("frozen", read("AGENTS.md"))
        for relative_path in (
            "README.md",
            "docs/gcp_deployment_guide.md",
            ".agents/skills/aetheromni-delivery/SKILL.md",
            ".github/workflows/ci.yml",
        ):
            self.assertNotIn("verify-pipeline.sh", read(relative_path), relative_path)

    def test_scanner_gates_enforce_ci_version_parity(self):
        checks = read("run_checks.sh")
        for function_name in (
            "verify_semgrep_ci_parity",
            "verify_ast_grep_ci_parity",
            "verify_surreal_ci_parity",
        ):
            self.assertIn(function_name, checks)
        self.assertIn("semgrep==[0-9]", checks)
        self.assertIn("semgrep==$ci_version", checks)
        self.assertIn("@ast-grep/cli@", checks)
        self.assertIn("download\\.surrealdb\\.com/v", checks)
        ci_match = re.search(
            r"download[.]surrealdb[.]com/v([0-9]+[.][0-9]+[.][0-9]+)", read(".github/workflows/ci.yml")
        )
        compose_match = re.search(r"surrealdb/surrealdb:v([0-9]+[.][0-9]+[.][0-9]+)", read("docker-compose.yml"))
        self.assertIsNotNone(ci_match)
        self.assertIsNotNone(compose_match)
        self.assertEqual(ci_match.group(1), compose_match.group(1))

    def test_agents_does_not_mirror_prompt_or_scanner_protocols(self):
        agents = read("AGENTS.md")
        self.assertNotIn("Standardized AI Agent Prompt & Steering Template", agents)
        self.assertNotIn("sonar:begin:codex-secrets-on-read", agents)
        self.assertNotIn("Before reading any file in this workspace", agents)

    def test_mcp_catalog_has_one_deployment_owner(self):
        phrase = "Sequential Thinking MCP"
        locations = [
            relative_path
            for relative_path in (
                "AGENTS.md",
                ".agents/skills/aetheromni-delivery/SKILL.md",
                "docs/gcp_deployment_guide.md",
            )
            if phrase in read(relative_path)
        ]
        self.assertEqual(locations, ["docs/gcp_deployment_guide.md"])

    def test_gcp_guide_section_numbers_are_unique_and_sequential(self):
        numbers = [
            int(match)
            for match in re.findall(r"^## (\d+)\. ", read("docs/gcp_deployment_guide.md"), flags=re.MULTILINE)
        ]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))

    def test_gcp_guide_keeps_one_reviewed_build_submission_command(self):
        self.assertEqual(
            read("docs/gcp_deployment_guide.md").count(
                "gcloud builds submit https://github.com/lucivskvn/AetherOmni.git"
            ),
            1,
        )

    def test_remote_delivery_guidance_matches_protected_main_contract(self):
        agents = read("AGENTS.md")
        self.assertIn("push a topic branch and open an auto-merge PR", agents)
        self.assertNotIn("push to `origin main` or open a PR", agents)
        self.assertIn("gh pr merge --auto --squash --delete-branch", agents)
        self.assertNotIn('gh pr create --title "<type>(<scope>): <description>" --body "<summary>" --auto', agents)
        skill = read(".agents/skills/aetheromni-delivery/SKILL.md")
        self.assertIn("gh pr merge --auto --squash --delete-branch", skill)
        self.assertNotIn('--body "<summary>" --auto', skill)
        self.assertIn("intentionally read-only mergeability guard", agents)
        self.assertNotIn("automatically keep the PR branch synchronized", agents)
        workflow = read(".github/workflows/auto-merge.yml")
        self.assertIn("name: PR Mergeability Guard", workflow)
        self.assertIn("contents: read", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("Auto-Sync, Conflict Guard & Auto-Merge", workflow)
