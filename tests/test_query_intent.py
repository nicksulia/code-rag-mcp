"""
Unit tests for deterministic QueryIntent classification and IntentProfile profiles.
"""

from dataclasses import FrozenInstanceError
import time
import unittest
from src.retriever import IntentProfile, QueryIntent, classify_query_intent


class TestQueryIntentClassifier(unittest.TestCase):
    def test_default_queries_and_empty_inputs(self):
        for query in (
            "",
            "   ",
            "create catalog",
            "get user id",
            "something unrelated",
            "service handler",
            "  GETUSERPROFILE  ",
            "process payment charge",
        ):
            with self.subTest(query=query):
                profile = classify_query_intent(query)
                self.assertEqual(profile.intent, QueryIntent.DEFAULT)
                self.assertEqual(profile.dense_weight_mult, 1.0)
                self.assertEqual(profile.sparse_weight_mult, 1.0)
                self.assertEqual(profile.sig_weight, 0.6)
                self.assertEqual(profile.path_weight, 3.0)
                self.assertIsNone(profile.override_test_penalty)
                self.assertIsNone(profile.override_fixture_penalty)
                self.assertIsNone(profile.suggested_expand)

    def test_intent_profile_is_frozen(self):
        profile = classify_query_intent("create catalog")
        self.assertIsInstance(profile, IntentProfile)
        with self.assertRaises(FrozenInstanceError):
            profile.sig_weight = 0.9  # type: ignore[misc]

    def test_exact_identifier_classification(self):
        symbol_queries = (
            "getUserProfile",
            "CreateCatalog",
            "HTTPServer",
            "OAuth2Client",
            "authenticate_user",
            "__init__",
            "std::vector",
            "ptr->value",
        )
        for query in symbol_queries:
            with self.subTest(query=query):
                profile = classify_query_intent(query)
                self.assertEqual(profile.intent, QueryIntent.EXACT_IDENTIFIER)
                self.assertEqual(profile.dense_weight_mult, 0.75)
                self.assertEqual(profile.sparse_weight_mult, 1.4)
                self.assertEqual(profile.sig_weight, 0.75)
                self.assertEqual(profile.path_weight, 3.0)
                self.assertEqual(profile.suggested_expand, "both")

        for path_query in (
            "src/retriever/hybrid_retriever.py",
            "user.profile",
            "auth_service.py",
        ):
            with self.subTest(query=path_query):
                profile = classify_query_intent(path_query)
                self.assertEqual(profile.intent, QueryIntent.EXACT_IDENTIFIER)
                self.assertEqual(profile.path_weight, 4.0)

    def test_conceptual_classification(self):
        for query in (
            "how does authentication work",
            "explain the retry architecture",
            "how to authenticate users",
            "why does indexing fail",
            "cache invalidation?",
            "request routing fallback strategy",
        ):
            with self.subTest(query=query):
                profile = classify_query_intent(query)
                self.assertEqual(profile.intent, QueryIntent.CONCEPTUAL)
                self.assertEqual(profile.dense_weight_mult, 1.3)
                self.assertEqual(profile.sparse_weight_mult, 0.75)
                self.assertEqual(profile.sig_weight, 0.45)
                self.assertEqual(profile.path_weight, 3.0)
                self.assertEqual(profile.suggested_expand, "upstream")

    def test_infra_schema_classification(self):
        for query in (
            "kubernetes deployment yaml",
            "sql schema migration",
            "dockerfile entrypoint",
            "package.json scripts",
            "deploy.yml",
            "service.proto",
        ):
            with self.subTest(query=query):
                profile = classify_query_intent(query)
                self.assertEqual(profile.intent, QueryIntent.INFRA_SCHEMA)
                self.assertEqual(profile.dense_weight_mult, 0.85)
                self.assertEqual(profile.sparse_weight_mult, 1.25)
                self.assertEqual(profile.sig_weight, 0.4)
                self.assertEqual(profile.path_weight, 4.5)
                self.assertIsNone(profile.override_test_penalty)
                self.assertIsNone(profile.override_fixture_penalty)

    def test_test_lookup_classification_and_non_test_words(self):
        for query in (
            "tests for create catalog",
            "auth fixture",
            "pytest fixture for catalog",
            "mock user store",
            "test_create_catalog",
            "catalog_test.go",
            "CatalogTests",
            "catalog.test.ts",
            "catalog.spec.tsx",
        ):
            with self.subTest(query=query):
                profile = classify_query_intent(query)
                self.assertEqual(profile.intent, QueryIntent.TEST_LOOKUP)
                self.assertEqual(profile.dense_weight_mult, 1.0)
                self.assertEqual(profile.sparse_weight_mult, 1.15)
                self.assertEqual(profile.sig_weight, 0.6)
                self.assertEqual(profile.path_weight, 4.0)
                self.assertEqual(profile.override_test_penalty, 1.0)
                self.assertEqual(profile.override_fixture_penalty, 1.0)

        # Non-test words containing "test" substrings must not trigger TEST_LOOKUP
        for query in ("latest", "Latest release", "contest rules", "attest token"):
            with self.subTest(non_test=query):
                profile = classify_query_intent(query)
                self.assertNotEqual(profile.intent, QueryIntent.TEST_LOOKUP)
                self.assertIsNone(profile.override_test_penalty)

    def test_precedence_order(self):
        self.assertEqual(classify_query_intent("test_config_loader").intent, QueryIntent.TEST_LOOKUP)
        self.assertEqual(classify_query_intent("kubernetes test fixture").intent, QueryIntent.TEST_LOOKUP)
        self.assertEqual(classify_query_intent("docker_compose.yaml").intent, QueryIntent.INFRA_SCHEMA)
        self.assertEqual(classify_query_intent("how does create_catalog work").intent, QueryIntent.EXACT_IDENTIFIER)
        self.assertEqual(classify_query_intent("where is CreateCatalog defined").intent, QueryIntent.EXACT_IDENTIFIER)

    def test_classification_latency_under_0_1_ms(self):
        samples = (
            "create catalog",
            "getUserProfile",
            "how does authentication work",
            "kubernetes deployment yaml",
            "pytest fixture for catalog",
            "latest release notes",
        )
        # Warm up regex engine once, then measure 1000 classifications per query
        for q in samples:
            classify_query_intent(q)

        iterations = 1000
        start = time.perf_counter()
        for _ in range(iterations):
            for q in samples:
                classify_query_intent(q)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        avg_ms_per_call = elapsed_ms / (iterations * len(samples))
        self.assertLess(avg_ms_per_call, 0.1)


if __name__ == "__main__":
    unittest.main()
