import tempfile
import unittest
from pathlib import Path

from check_action_pins import violations


class ActionPinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".github" / "workflows").mkdir(parents=True)

    def write(self, value):
        (self.root / ".github" / "workflows" / "ci.yml").write_text(value)

    def test_full_sha_passes(self):
        self.write("steps:\n  - uses: actions/checkout@" + "a" * 40 + "\n")
        self.assertEqual(violations(self.root), [])

    def test_mutable_tag_fails(self):
        self.write("steps:\n  - uses: actions/checkout@v4\n")
        self.assertEqual(len(violations(self.root)), 1)

    def test_local_action_allowed(self):
        self.write("steps:\n  - uses: ./local-action\n")
        self.assertEqual(violations(self.root), [])

    def test_unversioned_action_fails(self):
        self.write("steps:\n  - uses: owner/action\n")
        self.assertEqual(len(violations(self.root)), 1)


    def test_no_workflows_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertTrue(violations(Path(empty)))

    def test_escaped_yaml_key_cannot_hide_mutable_ref(self):
        self.write('jobs:\n  x:\n    steps:\n      - "us\\u0065s": evil/action@v1\n')
        self.assertTrue(violations(self.root))

    def test_composite_action_refs_are_scanned(self):
        self.write("steps:\n  - uses: ./.github/actions/local\n")
        action = self.root / ".github" / "actions" / "local"
        action.mkdir(parents=True)
        (action / "action.yml").write_text(
            "runs:\n  using: composite\n  steps:\n    - uses: evil/action@v1\n"
        )
        self.assertTrue(violations(self.root))

    def test_unpinned_container_image_fails_and_digest_passes(self):
        self.write("jobs:\n  x:\n    container: evil/image:latest\n    steps: []\n")
        self.assertTrue(violations(self.root))
        self.write("jobs:\n  x:\n    container: evil/image@sha256:" + "a" * 64 + "\n    steps: []\n")
        self.assertEqual(violations(self.root), [])

    def test_local_action_with_ref_or_traversal_fails(self):
        self.write("steps:\n  - uses: ./.github/actions/local@main\n")
        self.assertTrue(violations(self.root))
        self.write("steps:\n  - uses: ./../outside\n")
        self.assertTrue(violations(self.root))

    def test_flow_mapping_mutable_ref_fails(self):
        self.write("steps: [{uses: actions/checkout@v4}]\n")
        self.assertEqual(len(violations(self.root)), 1)


if __name__ == "__main__":
    unittest.main()
