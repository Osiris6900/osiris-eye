import tempfile
import unittest
from pathlib import Path
from check_action_pinning import inspect, check

class PinningTests(unittest.TestCase):
    def test_full_sha_and_local_action(self):
        data = "permissions:\n  contents: read\nsteps:\n  - uses: actions/checkout@" + "a"*40 + "\n  - uses: ./local\n"
        self.assertEqual(inspect(data, "ci.yml"), [])

    def test_mutable_ref_rejected(self):
        self.assertTrue(inspect("permissions:\n  contents: read\n- uses: actions/checkout@v4\n", "ci.yml"))

    def test_unpinned_docker_rejected(self):
        self.assertTrue(inspect("permissions:\n  contents: read\n- uses: docker://alpine:latest\n", "ci.yml"))

    def test_missing_permissions_rejected(self):
        self.assertTrue(inspect("- uses: actions/checkout@" + "a"*40, "ci.yml"))

    def test_empty_workflow_dir_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(check(temp))

    def test_scan_all_yaml_extensions(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "one.yml").write_text("permissions:\n  contents: read\n")
            Path(temp, "two.yaml").write_text("permissions:\n  contents: read\n- uses: actions/setup-python@v5\n")
            self.assertTrue(check(temp))

    def test_job_level_write_all_and_write_permissions_rejected(self):
        base = "permissions:\n  contents: read\njobs:\n  x:\n    runs-on: ubuntu-latest\n"
        self.assertTrue(inspect(base + "    permissions: write-all\n    steps: []\n", "ci.yml"))
        self.assertTrue(inspect(base + "    permissions:\n      contents: write\n    steps: []\n", "ci.yml"))
        self.assertTrue(inspect("permissions: write-all\njobs: {}\n", "ci.yml"))
        self.assertEqual(inspect(base + "    permissions:\n      contents: read\n    steps: []\n", "ci.yml"), [])

    def test_escaped_key_and_container_image_rejected(self):
        data = ('permissions:\n  contents: read\njobs:\n  x:\n'
                '    container: evil/image:latest\n    steps:\n'
                '      - "us\\u0065s": evil/action@v1\n')
        errors = inspect(data, "ci.yml")
        self.assertGreaterEqual(len(errors), 2, errors)

    def test_yaml_syntax_variants_cannot_hide_mutable_ref(self):
        # Flow mappings, quoted keys and space-before-colon are valid YAML
        # and previously bypassed the line-anchored regex entirely.
        for data in (
            "permissions:\n  contents: read\nsteps: [{uses: actions/checkout@v4}]\n",
            'permissions:\n  contents: read\nsteps:\n  - "uses": actions/checkout@v4\n',
            "permissions:\n  contents: read\nsteps:\n  - uses : actions/checkout@v4\n",
        ):
            self.assertTrue(inspect(data, "ci.yml"), data)

    def test_top_level_write_exception_still_rejected(self):
        # WRITE_EXCEPTIONS are job-scoped release jobs, never top-level.
        data = ("permissions:\n  contents: write\njobs:\n  x:\n"
                "    runs-on: ubuntu-latest\n    steps: [{run: 'true'}]\n")
        self.assertTrue(inspect(data, "release-pipeline.yml"))

    def test_unknown_scope_rejected(self):
        data = ("permissions:\n  bogus-scope: read\njobs:\n  x:\n"
                "    runs-on: ubuntu-latest\n    steps: [{run: 'true'}]\n")
        self.assertTrue(inspect(data, "ci.yml"))

    def test_container_or_service_without_image_rejected(self):
        base = "permissions:\n  contents: read\njobs:\n  x:\n    runs-on: ubuntu-latest\n"
        self.assertTrue(inspect(base + "    container: {options: '--privileged'}\n    steps: [{run: 'true'}]\n", "ci.yml"))
        self.assertTrue(inspect(base + "    services: {db: {options: x}}\n    steps: [{run: 'true'}]\n", "ci.yml"))
        self.assertTrue(inspect(base + "    services: [db]\n    steps: [{run: 'true'}]\n", "ci.yml"))

    def test_absolute_dockerfile_image_rejected(self):
        base = "permissions:\n  contents: read\njobs:\n  x:\n    runs-on: ubuntu-latest\n"
        self.assertTrue(inspect(base + "    container: /etc/passwd/Dockerfile\n    steps: [{run: 'true'}]\n", "ci.yml"))

    def test_workflow_without_jobs_rejected_by_check(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "ci.yml").write_text("permissions:\n  contents: read\n")
            self.assertTrue(check(temp))

if __name__ == "__main__":
    unittest.main()
