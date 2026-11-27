"""Trusted acceptance parent; deliberately never adds /candidate to sys.path."""
import importlib.util
import json
import os
import stat
import sys
import unittest

sys.path.insert(0, "/runner")


def main():
    nonce = sys.argv[1]
    verification_role = sys.argv[2] if len(sys.argv) > 2 else None
    acceptance = "/trusted/test_acceptance.py"
    if verification_role == "maintainer":
        directory = os.stat("/root", follow_symlinks=False)
        if (os.geteuid() != 0 or directory.st_uid != 0 or not stat.S_ISDIR(directory.st_mode)
                or directory.st_mode & 0o077):
            raise RuntimeError("Maintainer suite mount is not isolated")
        from bridge import restrict_candidate_identity
        restrict_candidate_identity()
        acceptance = "/root/.agentforge-private-suite.py"
    spec = importlib.util.spec_from_file_location("frozen_acceptance", acceptance)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    discovered = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    passed = discovered > 0 and result.testsRun == discovered and result.wasSuccessful() and not result.skipped and not result.expectedFailures
    attestation = {"nonce": nonce, "tests": result.testsRun, "discovered": discovered, "passed": passed,
                   "failures": len(result.failures), "errors": len(result.errors), "skipped": len(result.skipped),
                   "expected_failures": len(result.expectedFailures)}
    if verification_role is not None:
        attestation.update(verification_role=verification_role, verification_kind="python")
    print("AGENTFORGE_AUTONOMOUS=" + json.dumps(attestation, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
