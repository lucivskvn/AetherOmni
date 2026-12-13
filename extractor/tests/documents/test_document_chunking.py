from django.test import TestCase

from extractor.documents.document_chunking import chunk_document_semantically


class SemanticChunkerTestCase(TestCase):
    """Verifies that markdown files split nicely on clean double newline boundaries."""

    def test_chunker_basic(self):
        text = "Paragraph 1 is here.\n\nParagraph 2 is slightly longer but splits on newline boundaries.\n\nParagraph 3 is also here."
        chunks = chunk_document_semantically(text, max_chunk_size=100)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(
            chunks[0], "Paragraph 1 is here.\n\nParagraph 2 is slightly longer but splits on newline boundaries."
        )
        self.assertEqual(chunks[1], "Paragraph 3 is also here.")
