#!/usr/bin/env python3
"""examples/instance-home and the platform's examples/instance hold some files under one path. SHARED are the same data:
each equals the platform's, byte for byte, at compat.yml's ci_platform_sha. OWN are this example's (the home entries,
its own generated secrets). A path in both trees is in one of the two lists, so a new one is classified, not assumed.
Needs the platform checked out beside this repository, at that commit."""
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
HOME_EXAMPLE, PLATFORM_EXAMPLE = ROOT / "examples/instance-home", PLATFORM / "examples/instance"
SHARED = {"docs/tenant-versions.md", "inventory/group_vars/all/generated.yml", "inventory/group_vars/all/tenant-versions.yml",
          "secrets/ci-authkey.sops.yaml", "secrets/deploy-authkey.sops.yaml", "tenants/ok-files/manifest.yml",
          "tenants/ok-mcp/manifest.yml", "tenants/ok/manifest.yml", "tenants/registry.yml"}
# {path: why this example's differs}
OWN = {
    ".sops.yaml": "the node example's two rules",
    "README.md": "describes this example",
    "inventory/group_vars/all/main.yml": "the home entries",
    "inventory/hosts.yml": "the home host groups",
    "inventory/known_hosts": "the home hosts' keys",
    "policy/policy.hujson": "the home tags and their grants",
    "secrets/home.sops.yaml": "generated for this example (example-secrets.py --home)",
    "secrets/platform.sops.yaml": "generated for this example, with the app clients' secrets",
    "secrets/tenants/ok-files.sops.yaml": "generated for this example",
    "secrets/tenants/ok.sops.yaml": "generated for this example",
}


def files(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class ExampleShared(unittest.TestCase):
    def test_the_platform_checkout_is_at_ci_platform_sha(self):
        pin = yaml.safe_load((ROOT / "compat.yml").read_text())["ci_platform_sha"]
        head = subprocess.run(["git", "-C", str(PLATFORM), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, pin, "the platform beside this repository is not at compat.yml's ci_platform_sha")

    def test_every_path_in_both_examples_is_shared_or_this_examples_own(self):
        both = files(HOME_EXAMPLE) & files(PLATFORM_EXAMPLE)
        self.assertFalse(SHARED & set(OWN))
        self.assertEqual(both, SHARED | set(OWN))

    def test_each_shared_file_equals_the_platforms(self):
        for rel in sorted(SHARED):
            with self.subTest(file=rel):
                self.assertEqual((HOME_EXAMPLE / rel).read_bytes(), (PLATFORM_EXAMPLE / rel).read_bytes(),
                                 "drift: copy the platform's file at ci_platform_sha, or move it to OWN with its reason")

    def test_each_own_file_differs(self):
        """One that has come to equal the platform's is shared data: it belongs in SHARED, where drift fails."""
        for rel in sorted(OWN):
            with self.subTest(file=rel):
                self.assertNotEqual((HOME_EXAMPLE / rel).read_bytes(), (PLATFORM_EXAMPLE / rel).read_bytes())


if __name__ == "__main__":
    unittest.main()
