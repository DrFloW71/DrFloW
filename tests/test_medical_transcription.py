from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from medical_transcription import (
    DEFAULT_MEDICAL_WHISPER_PROMPT,
    build_dynamic_whisper_prompt,
    build_hotword_bundle,
    clean_weda_medical_context,
    extract_weda_hotwords,
    load_dictation_glossary,
    save_dictation_glossary,
)


class MedicalPromptTests(unittest.TestCase):
    def test_default_prompt_is_used_without_context(self):
        final, dynamic = build_dynamic_whisper_prompt("")
        self.assertEqual(final, DEFAULT_MEDICAL_WHISPER_PROMPT)
        self.assertEqual(dynamic, "")

    def test_context_is_cleaned_limited_and_html_free(self):
        final, dynamic = build_dynamic_whisper_prompt(
            "Prompt base",
            "<b>Traitements</b>: Eliquis, ramipril.\nURL: https://weda.test/patient\nMenu Fermer",
            max_dynamic_characters=45,
        )
        self.assertNotIn("<b>", final)
        self.assertNotIn("https://", final)
        self.assertLessEqual(len(dynamic), 45)
        self.assertIn("Contexte patient possible", final)

    def test_context_can_be_disabled(self):
        final, dynamic = build_dynamic_whisper_prompt("Base", "Traitements: Eliquis", include_weda_context=False)
        self.assertEqual((final, dynamic), ("Base", ""))

    def test_repeated_context_chunks_are_removed(self):
        cleaned = clean_weda_medical_context("Diabète type 2. Diabète type 2. Metformine")
        self.assertEqual(cleaned.casefold().count("diabète type 2"), 1)


class HotwordTests(unittest.TestCase):
    def test_extracts_prioritized_medical_sections_and_filters_generic_words(self):
        terms = extract_weda_hotwords(
            "Traitements: Eliquis, Metformine\n"
            "Allergies: pénicilline\n"
            "Antécédents: diabète de type 2\n"
            "Autre: patient, consultation"
        )
        self.assertEqual(terms[:2], ["Eliquis", "Metformine"])
        self.assertIn("pénicilline", terms)
        self.assertNotIn("patient", [term.casefold() for term in terms])

    def test_bundle_deduplicates_case_and_respects_limits(self):
        bundle = build_hotword_bundle(
            ["Eliquis", "NT-proBNP"],
            "Traitements: eliquis, Metformine, Ramipril",
            ["ÉLIQUIS", "Forxiga"],
            max_hotwords=3,
            max_characters=100,
        )
        self.assertEqual(len(bundle.final), 3)
        self.assertEqual(sum(term.casefold() == "eliquis" for term in bundle.final), 1)

    def test_bundle_works_without_weda_context(self):
        bundle = build_hotword_bundle(["créatininémie"], "")
        self.assertEqual(bundle.weda, ())
        self.assertEqual(bundle.final, ("créatininémie",))

    def test_glossary_spellings_have_priority_and_are_kept_whole(self):
        bundle = build_hotword_bundle(
            ["eclat", "terme médical"], "Examen: radio", ["ÉCLAT"],
            glossary=["Saint-Exemple", "Éclat", "eclat", "A" * 61],
            max_hotwords=3,
        )
        self.assertEqual(bundle.glossary, ("Saint-Exemple", "Éclat"))
        self.assertEqual(bundle.final, ("Saint-Exemple", "Éclat", "terme médical"))
        limited = build_hotword_bundle([], glossary=bundle.glossary, max_characters=len("Saint-Exemple"))
        self.assertEqual(limited.glossary, ("Saint-Exemple",))
        self.assertEqual(limited.whisper_options()["glossary_count"], 1)


class DictationGlossaryStorageTests(unittest.TestCase):
    def test_save_reload_edit_and_clear(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data" / "dictation_glossary.txt"
            self.assertEqual(load_dictation_glossary(path), ())
            self.assertFalse(path.exists())
            terms = save_dictation_glossary(path, "  L’Éclat   Bleu \n\nL’éclat bleu\r\niMarque\nMaison, Atelier; Sud")
            self.assertEqual(terms, ("L’Éclat Bleu", "iMarque", "Maison, Atelier; Sud"))
            self.assertEqual(load_dictation_glossary(path), terms)
            save_dictation_glossary(path, "iMarque")
            self.assertEqual(load_dictation_glossary(path), ("iMarque",))
            save_dictation_glossary(path, "")
            self.assertEqual(load_dictation_glossary(path), ())

    def test_failed_save_preserves_previous_terms(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dictation_glossary.txt"
            save_dictation_glossary(path, "Première graphie")
            with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
                save_dictation_glossary(path, "Autre graphie")
            with self.assertRaisesRegex(ValueError, "limite de 60"):
                save_dictation_glossary(path, "x" * 61)
            self.assertEqual(load_dictation_glossary(path), ("Première graphie",))
            self.assertEqual(list(path.parent.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
