import unittest

from mexc_beast.safe_repair import RepairError, _validate_patch_scope


class SafeRepairTests(unittest.TestCase):
    def test_allows_source_and_regression_test_patch(self):
        patch = """diff --git a/src/mexc_beast/example.py b/src/mexc_beast/example.py
--- a/src/mexc_beast/example.py
+++ b/src/mexc_beast/example.py
@@ -1 +1 @@
-a
+b
"""
        self.assertEqual(_validate_patch_scope(patch),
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
            _validate_patch_scope(patch)

    def test_rejects_path_traversal(self):
        patch = """--- a/src/mexc_beast/../../secrets.txt
+++ b/src/mexc_beast/../../secrets.txt
"""
        with self.assertRaises(RepairError):
            _validate_patch_scope(patch)


if __name__ == "__main__":
    unittest.main()
