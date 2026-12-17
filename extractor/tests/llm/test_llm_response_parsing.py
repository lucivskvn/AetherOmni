"""Direct tests for extractor.llm.llm_response_parsing pure helpers."""

import json

from django.test import SimpleTestCase

from extractor.llm import llm_response_parsing as lrp


class ParseYamlBlockTests(SimpleTestCase):
    def test_none_yaml_returns_text_unchanged(self):
        yaml_block, text = lrp._parse_yaml_block("Just markdown body.")
        self.assertEqual(yaml_block, "")
        self.assertEqual(text, "Just markdown body.")

    def test_fenced_yaml_block(self):
        raw = "```yaml\ntitle: My Doc\nauthor: A\n```\n\nBody text."
        yaml_block, text = lrp._parse_yaml_block(raw)
        self.assertIn("title: My Doc", yaml_block)
        self.assertEqual(text.strip(), "Body text.")

    def test_fenced_yaml_does_not_swallow_later_fences(self):
        # Regression: a greedy `(.*)` capture ran to the LAST ``` in the
        # output, so a fenced yaml block followed by the ````json Q&A fence
        # swallowed the entire body and dataset into yaml_metadata.
        raw = '```yaml\ntitle: T\n```\nRefined body.\n````json\n[{"question": "Q1", "answer": "A1"}]\n````\n'
        text, yaml_block, qa = lrp.parse_refinement_output(raw)
        self.assertIn("title: T", yaml_block)
        self.assertIn("Refined body.", text)
        self.assertNotIn("question", yaml_block)
        self.assertEqual(len(qa), 1)
        self.assertEqual(qa[0]["question"], "Q1")

    def test_frontmatter_block(self):
        raw = "---\ntitle: T\n---\nBody."
        yaml_block, text = lrp._parse_yaml_block(raw)
        self.assertIn("title: T", yaml_block)
        self.assertEqual(text.strip(), "Body.")

    def test_direct_kv_block_ending_with_dashes(self):
        raw = "title: Direct\nlicense: MIT\n---\nBody after."
        yaml_block, text = lrp._parse_yaml_block(raw)
        self.assertIn("title: Direct", yaml_block)
        self.assertEqual(text.strip(), "Body after.")

    def test_fallback_frontmatter_mid_text(self):
        # Case 4: re.search with MULTILINE finds a frontmatter block not at
        # the very start of the output.
        raw = "Intro line.\n---\ntitle: Loose\n---\nBody."
        yaml_block, text = lrp._parse_yaml_block(raw)
        self.assertIn("title: Loose", yaml_block)
        self.assertIn("Body.", text)


class ExtractBalancedQaObjectsTests(SimpleTestCase):
    def test_extracts_valid_qa_dicts(self):
        raw = 'noise {"question": "Q1", "answer": "A1"} tail {"question": "Q2", "answer": "A2"}'
        items = lrp._extract_balanced_qa_objects(raw)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["question"], "Q1")

    def test_skips_dicts_missing_qa_keys(self):
        raw = '{"foo": 1} {"question": "Q", "answer": "A"}'
        items = lrp._extract_balanced_qa_objects(raw)
        self.assertEqual(len(items), 1)

    def test_braces_inside_strings_do_not_unbalance(self):
        raw = '{"question": "what is {x}?", "answer": "a } brace"}'
        items = lrp._extract_balanced_qa_objects(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["answer"], "a } brace")

    def test_escaped_quotes_inside_strings(self):
        raw = r'{"question": "say \"hi\" now", "answer": "ok"}'
        items = lrp._extract_balanced_qa_objects(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["question"], 'say "hi" now')

    def test_unbalanced_brace_returns_empty(self):
        self.assertEqual(lrp._extract_balanced_qa_objects('{"question": "Q"'), [])

    def test_no_objects_returns_empty(self):
        self.assertEqual(lrp._extract_balanced_qa_objects("plain text"), [])


class RepairAndParseQaJsonTests(SimpleTestCase):
    def test_valid_json_array(self):
        raw = json.dumps([{"question": "Q", "answer": "A"}])
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(len(items), 1)

    def test_non_list_json_returns_empty(self):
        self.assertEqual(lrp._repair_and_parse_qa_json('{"question": "Q"}'), [])

    def test_direct_parse_filters_wrong_shaped_items(self):
        # A syntactically valid JSON list must still satisfy the Q&A shape —
        # schema drift or document-injected arrays must not reach qa_dataset
        # and contaminate SFT training exports.
        raw = json.dumps(
            [
                {"question": "Q", "answer": "A"},
                {"q": "wrong keys", "a": "wrong keys"},
                [1, 2, 3],
                "plain string",
                {"question": "missing answer"},
            ]
        )
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(items, [{"question": "Q", "answer": "A"}])

    def test_value_type_contamination_filtered_on_every_path(self):
        # Key presence alone is not the shape: nested objects, arrays, and
        # non-string values must be rejected on the direct, repair, and
        # balanced-extraction paths alike — they would otherwise serialize
        # into SFT export rows as type-corrupted training data.
        raw = json.dumps(
            [
                {"question": "Q", "answer": "A"},
                {"question": {"nested": "object"}, "answer": "A"},
                {"question": "Q", "answer": ["list", "valued"]},
                {"question": None, "answer": "A"},
                {"question": 42, "answer": "A"},
            ]
        )
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(items, [{"question": "Q", "answer": "A"}])
        balanced = lrp._extract_balanced_qa_objects(
            '{"question": {"x": 1}, "answer": "A"} {"question": "Q", "answer": "A"}'
        )
        self.assertEqual(balanced, [{"question": "Q", "answer": "A"}])

    def test_repair_path_filters_wrong_shaped_items(self):
        raw = '[{"question": "Q", "answer": "A"}, {"q": "x", "a": "y"}'
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(items, [{"question": "Q", "answer": "A"}])

    def test_empty_input(self):
        self.assertEqual(lrp._repair_and_parse_qa_json("   "), [])

    def test_missing_closing_bracket_repaired(self):
        raw = '[{"question": "Q", "answer": "A"}'
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(len(items), 1)

    def test_malformed_falls_back_to_object_extraction(self):
        raw = 'garbage {"question": "Q", "answer": "A"} trailing'
        items = lrp._repair_and_parse_qa_json(raw)
        self.assertEqual(len(items), 1)


class ParseRefinementOutputTests(SimpleTestCase):
    def test_none_output(self):
        text, yaml_block, qa = lrp.parse_refinement_output(None)
        self.assertEqual((text, yaml_block, qa), ("", "", []))

    def test_empty_output(self):
        text, yaml_block, qa = lrp.parse_refinement_output("")
        self.assertEqual((text, yaml_block, qa), ("", "", []))

    def test_full_pipeline_yaml_and_qa(self):
        raw = '---\ntitle: Doc\n---\nRefined body.\n```json\n[{"question": "Q1", "answer": "A1"}]\n```\n'
        text, yaml_block, qa = lrp.parse_refinement_output(raw)
        self.assertIn("title: Doc", yaml_block)
        self.assertIn("Refined body.", text)
        self.assertEqual(len(qa), 1)
        self.assertEqual(qa[0]["question"], "Q1")

    def test_json_block_removed_from_text(self):
        raw = 'Body.\n```json\n[{"question": "Q", "answer": "A"}]\n```\n'
        text, _, qa = lrp.parse_refinement_output(raw)
        self.assertNotIn("question", text)
        self.assertEqual(len(qa), 1)

    def test_trailing_backticks_stripped(self):
        # Stray fence fragments around the body are trimmed; a *complete*
        # fenced block is instead parsed as a YAML block by _parse_yaml_block.
        text, _, _ = lrp.parse_refinement_output("``Body text``")
        self.assertEqual(text, "Body text")

    def test_heading_lines_before_json_preserved(self):
        # Regression: the refinement prompt mandates "# / ## / ###" hierarchy
        # headings, but a blanket `\\n#...` strip deleted every heading line
        # before the Q&A fence, silently flattening curated documents.
        raw = 'Body line.\n# Section Title\n## Subsection\n### Detail\n```json\n[{"question": "Q", "answer": "A"}]\n```'
        text, _, qa = lrp.parse_refinement_output(raw)
        self.assertIn("# Section Title", text)
        self.assertIn("## Subsection", text)
        self.assertIn("### Detail", text)
        self.assertEqual(len(qa), 1)
