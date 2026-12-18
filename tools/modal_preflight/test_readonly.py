"""Offline unit tests of our boundary, not a Modal emulator or a bill."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
import readonly as r


class ReadonlyContracts(unittest.TestCase):
    def test_empty_read_only_real_entrypoint(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(r, "query", side_effect=AssertionError):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(r.main(["--read-only"]), 2)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["connection"], "no_credentials_in_this_process")
        self.assertEqual(receipt["decision"], "NO_SUBMIT")
        self.assertIsNone(receipt["gpu_available_now"])
        self.assertIsNone(receipt["net_workspace_spend_limit_usd"])

    def test_default_no_network(self):
        with patch.object(r, "environment", side_effect=AssertionError), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(r.main([]), 2)
        self.assertEqual(json.loads(out.getvalue())["connection"], "not_requested")

    def test_summary_and_minimization(self):
        raw = b'{"metered_cost":"9.125","billed_cost":"0","adjustments":{"private":"ignored"},"metered_cost_breakdown":{},"unrelated":"private"}'
        self.assertEqual(r.summary(raw), {"metered_cost_usd":"9.125", "billed_cost_usd":"0"})

    def test_duplicate_and_oversize(self):
        for b in (b'{"x":1,"x":2}', b'[]', b'null', bytes(r.MAX_BYTES+1), b'\xff'):
            with self.subTest(b=repr(b[:32])), self.assertRaises(ValueError):
                r.parsed(b)

    def test_reject_invalid_and_unbounded_money(self):
        for v in (None, 1, True, "NaN", "Infinity", "1e999", "-1", "", "0E-88", " 0", "1,50"):
            with self.subTest(v=v), self.assertRaises(ValueError):
                r.amount(v)
        self.assertEqual(r.amount("2.2E-7"), "0.00000022")
        self.assertEqual(r.amount("-1.23", allow_negative=True), "-1.23")

    def test_no_evidence_from_broken_summary(self):
        for b in (b'{}', b'{"metered_cost":"0","billed_cost":"0"}',
                  b'{"metered_cost":false,"billed_cost":"0","adjustments":{},"metered_cost_breakdown":{}}'):
            with self.assertRaises(ValueError): r.summary(b)

    def test_rates_are_not_gpu_availability(self):
        self.assertEqual(r.rates(b'{"example_unit":"1E-6"}')["provider_rates_original_units"], {"example_unit":"0.000001"})
        for b in (b'{}', b'{"unit":"-1"}', b'{"a":false}', b'{"bad\\nkey":"1"}'):
            with self.assertRaises(ValueError): r.rates(b)
        self.assertIsNone(r.base_status("2026-12")["gpu_entitlement"])

    def test_child_env_is_tightly_scoped(self):
        fake = {r.AUTH_KEYS[0]: "local-test-id", r.AUTH_KEYS[1]:"local-test-secret",
                "MODAL_SERVER_URL":"https://invalid.example", "LD_PRELOAD":"bad", "HTTP_PROXY":"bad", "HOME":"bad"}
        with patch.dict(os.environ, fake, clear=True):
            env = r.environment()
        self.assertEqual(env["MODAL_SERVER_URL"], "https://api.modal.com")
        self.assertEqual(env["MODAL_CONFIG_PATH"], os.devnull)
        self.assertNotIn("HTTP_PROXY", env)
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotEqual(env["HOME"], "bad")

    def test_wrong_sdk_never_queries(self):
        with patch.object(r, "environment", return_value={"EXAMPLE":"unused"}), \
             patch.object(r.metadata, "version",return_value="0.0.1"), \
             patch.object(r, "query",side_effect=AssertionError), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(r.main(["--read-only"]), 2)
        self.assertEqual(json.loads(out.getvalue())["connection"], "reviewed_sdk_not_installed")

    def test_private_atomic_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            path = Path(d) / "local.json"
            r.private_file(path, {"test": "private"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError): r.private_file(path, {"test": "new"})
            self.assertEqual(json.loads(path.read_text()), {"test":"private"})
            self.assertEqual(len(list(Path(d).iterdir())),1)

    def test_refuse_public_private_file(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            path = Path(d)/"x"
            with patch.dict(os.environ, {"CI":"true"}), self.assertRaises(ValueError):
                r.private_file(path, {"x":1})
            Path(d).chmod(0o755)
            with self.assertRaises(ValueError): r.private_file(path, {"x":1})
            self.assertFalse(path.exists())

    def test_private_output_rejects_separate_git_checkout(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            repo = Path(d)
            (repo / ".git").write_text("gitdir: elsewhere")
            private = repo / "separate"
            private.mkdir(mode=0o700)
            with self.assertRaises(ValueError): r.private_file(private / "result.json", {})
            self.assertFalse((private / "result.json").exists())

    def test_symlinks_refused_and_worktree_not_written(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            dest = Path(d)/"link"
            dest.symlink_to(Path(d)/"missing")
            with self.assertRaises(FileExistsError): r.private_file(dest, {})
            self.assertFalse((Path(d)/"missing").exists())
            with self.assertRaises(ValueError): r.private_file(Path.cwd()/"must-not-create", {})


if __name__ == "__main__":
    unittest.main()
