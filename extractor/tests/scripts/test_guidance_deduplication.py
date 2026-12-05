"""Regression tests for canonical, non-duplicated repository guidance."""

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]


def read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


class GuidanceDeduplicationTestCase(SimpleTestCase):
    def test_compatibility_instruction_files_are_pointers(self):
        for relative_path in (".cursorrules", ".github/copilot-instructions.md"):
            text = read(relative_path)
            self.assertIn("AGENTS.md", text)
            self.assertIn("docs/scanner_setup.md", text)
            self.assertLess(len(text.splitlines()), 30, relative_path)
            self.assertNotIn("Runtime reliability contracts", text)
            self.assertNotIn("MANDATORY WORKFLOW", text)

    def test_scanner_setup_is_single_canonical_reference(self):
        scanner_doc = read("docs/scanner_setup.md")
        self.assertIn("SonarCloud connection and analysis scope", scanner_doc)
        self.assertIn("Semgrep", scanner_doc)
        self.assertIn("Desloppify", scanner_doc)
        for relative_path in (
            "README.md",
            "docs/gcp_deployment_guide.md",
            ".agents/skills/aetheromni-delivery/SKILL.md",
            ".github/instructions/sonarqube_mcp.instructions.md",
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
            ".github/instructions/sonarqube_mcp.instructions.md",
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
