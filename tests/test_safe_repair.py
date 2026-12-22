import unittest

from mexc_beast.safe_repair import RepairError, validate_patch_scope


class SafeRepairTests(unittest.TestCase):
    def test_allows_source_and_regression_test_patch(self):
        patch = """diff --git a/src/mexc_beast/example.py b/src/mexc_beast/example.py
--- a/src/mexc_beast/example.py
+++ b/src/mexc_beast/example.py
@@ -1 +1 @@
-a
+b
"""
        self.assertEqual(validate_patch_scope(patch),
                         ["src/mexc_beast/example.py"])

    def test_rejects_workflow_or_credentials_changes(self):
        patch = """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1 +1 @@
-a
+b
"""
        with self.assertRaisesRegex(RepairError, "protected"):
            validate_patch_scope(patch)

    def test_rejects_protected_rename_even_without_content_hunks(self):
        patch = """diff --git a/src/mexc_beast/old.py b/.github/workflows/ci.yml
similarity index 100%
rename from src/mexc_beast/old.py
rename to .github/workflows/ci.yml
"""
        with self.assertRaisesRegex(RepairError, "protected"):
            validate_patch_scope(patch)

    def test_rejects_path_traversal(self):
        patch = """--- a/src/mexc_beast/../../secrets.txt
+++ b/src/mexc_beast/../../secrets.txt
"""
        with self.assertRaises(RepairError):
            validate_patch_scope(patch)


if __name__ == "__main__":
    unittest.main()
