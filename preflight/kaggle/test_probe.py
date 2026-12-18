import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import probe as p

NOW = datetime(2026, 12, 18, 13, tzinfo=timezone.utc)
def body(**kw):
    fields = dict(totalTimeAllowed="120.2s", timeUsed="1.3s", timeReserved="2.01s", isPayToScaleEnabled=False)
    fields.update(kw)
    return json.dumps({"gpuQuota":fields, "quotaRefreshTime":"2026-12-19T13:01:04Z"}).encode()


class TestRead(unittest.TestCase):
    def test_complete(self):
        r = p.decode(body(),NOW)
        self.assertEqual(r["schema"],2)
        self.assertEqual(r["read_status"],"quota_response_received")
        self.assertEqual(r["quota_status"],"observed")
        self.assertEqual(r["cost_status"],"unverified")
        self.assertEqual(r["remaining_seconds_floor"],116)
        self.assertEqual(r["used_ns"],1300000000)
        self.assertIs(r["pay_to_scale_enabled_reported"],False)
        self.assertIsNone(r["price_usd"])
        self.assertFalse(r["launch_authorized"])

    def test_distinguish_missing_and_zero(self):
        empty = p.decode(b'{"gpuQuota":{}}',NOW)
        self.assertIsNone(empty["pay_to_scale_enabled_reported"])
        self.assertIsNone(empty["remaining_seconds_floor"])
        self.assertEqual(empty["read_status"],"quota_response_received")
        self.assertEqual(empty["quota_status"],"unknown_window")
        self.assertEqual(empty["cost_status"],"unverified")
        self.assertFalse(empty["launch_authorized"])
        zero = p.decode(body(totalTimeAllowed="0s",timeUsed="0s",timeReserved="0s"), NOW)
        self.assertEqual(zero["remaining_seconds_floor"],0)

    def test_paid_flag_not_suppressed(self):
        r = p.decode(body(isPayToScaleEnabled=True),NOW)
        self.assertIs(r["pay_to_scale_enabled_reported"],True)
        self.assertEqual(r["remaining_seconds_floor"],116)  # quota is not a price
        self.assertIsNone(r["price_usd"])
        self.assertFalse(r["launch_authorized"])

    def test_optional_timestamp(self):
        r=p.decode(b'{"gpuQuota":{"timeUsed":"1s"}}',NOW)
        self.assertIsNone(r["window_reset_utc"])
        self.assertIsNone(r["window_reset_in_future"])

    def test_complete_durations_without_refresh_are_not_current(self):
        raw = json.loads(body())
        for refresh in ["omitted", None]:
            if refresh == "omitted":
                del raw["quotaRefreshTime"]
            else:
                raw["quotaRefreshTime"] = refresh
            r = p.decode(json.dumps(raw).encode(), NOW)
            self.assertEqual(r["total_ns"],120200000000)
            self.assertIsNone(r["remaining_seconds_floor"])
            self.assertEqual(r["quota_status"],"unknown_window")
            self.assertFalse(r["launch_authorized"])

    def test_fresh_window_without_duration_is_not_observed(self):
        r = p.decode(body(timeReserved=None),NOW)
        self.assertTrue(r["window_reset_in_future"])
        self.assertIsNone(r["remaining_seconds_floor"])
        self.assertEqual(r["quota_status"],"incomplete_durations")

    def test_window_expired_or_at_boundary(self):
        for timestamp in [b"2026-12-17T13:01:04Z", b"2026-12-18T13:00:00Z"]:
            r=p.decode(body().replace(b"2026-12-19T13:01:04Z", timestamp),NOW)
            self.assertIs(r["window_reset_in_future"],False)
            self.assertEqual(r["quota_status"],"stale_window")
            self.assertIsNone(r["remaining_seconds_floor"])

    def test_durations_and_pay_flag(self):
        for bad in ["-1s","1e2s",True,3,{}, "1.0000000000s","0.1","9494949494949s"]:
            with self.subTest(bad=bad),self.assertRaises(p.Refused):
                p.decode(body(timeUsed=bad),NOW)
        for bad in ["false",0,1]:
            with self.subTest(bad=bad),self.assertRaises(p.Refused):
                p.decode(body(isPayToScaleEnabled=bad),NOW)

    def test_inconsistency(self):
        with self.assertRaises(p.Refused):
            p.decode(body(totalTimeAllowed="2s"),NOW)

    def test_unexpected_inputs(self):
        for bad in [b'{"gpuQuota":{},"gpuQuota":{}}',b'{"gpuQuota":{"x":NaN}}',b"[]",b"{}",
                    b"INVALID_TOKEN", b"{}"*20000, b'{"gpuQuota":[]}', b'{"gpuQuota":{},"error":null}',
                    b'{"gpuQuota":{},"quotaRefreshTime":"2026-99-09T00:00:00Z"}']:
            with self.subTest(bad=bad[:120]),self.assertRaises(p.Refused):
                p.decode(bad,NOW)

    def test_no_data_pass_through(self):
        r=p.decode(b'{"username":"PRIVATE","gpuQuota":{"other":"PRIVATE"},"tpuQuota":{"leak":"PRIVATE"}}',NOW)
        self.assertNotIn("PRIVATE",json.dumps(r))
        self.assertNotIn("username",r)
        for k in ("device_count","private_destination_verified","effective_server_timeout_seconds",
                  "version_to_cancellable_session_verified","gpu_models_available"):
            self.assertIsNone(r[k])

    def test_http_framing(self):
        wire = body() + b"\n200\napplication/json; charset=UTF-8"
        self.assertEqual(p.decode_http(wire,NOW)["remaining_seconds_floor"],116)
        for code,ctype in [(b"302",b"application/json"),(b"401",b"application/json"),(b"200",b"text/html")]:
            with self.assertRaises(p.Refused):
                p.decode_http(body()+b"\n"+code+b"\n"+ctype,NOW)
        with self.assertRaises(p.Refused):
            p.decode_http(b"no trailer",NOW)

    def test_fixed_wire(self):
        a=p.curl_args()
        self.assertEqual([x for x in a if x.startswith("https:")],[p.HOST_RPC])
        self.assertEqual(a[a.index("--data-binary")+1],"{}")
        self.assertEqual(a[a.index("--noproxy")+1],"*")
        self.assertEqual(a[:2],["/usr/bin/curl","-q"])
        self.assertNotIn("--location",a)
        self.assertNotIn("--retry",a)
        self.assertNotIn("--insecure",a)
        self.assertNotIn("SaveKernel"," ".join(a))

    def test_without_auth_does_not_open_socket(self):
        with patch.dict(os.environ,{},clear=True),patch("subprocess.run",side_effect=AssertionError),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(["--public-status"]),2)

    def test_no_private_ci_before_lookup(self):
        with patch.dict(os.environ,{"GITHUB_ACTIONS":"true"},clear=True),patch.object(p,"read_live",side_effect=AssertionError),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(["--private-report","do-not-create"]),2)

    def test_public_status_never_contains_values(self):
        out=io.StringIO()
        with patch.object(p,"read_live",return_value={"private":"do-not-log"}),contextlib.redirect_stdout(out):
            self.assertEqual(p.main(["--public-status"]),0)
        self.assertEqual(out.getvalue(),"Read-only observation completed; no compute or launch authorization.\n")

    def test_private_report_is_exclusive(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{},clear=True):
            path=Path(d)/"report"
            p.save_private(path,{"example":True})
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError):
                p.save_private(path,{"example":False})
            self.assertEqual(json.loads(path.read_bytes()),{"example":True})
            link=Path(d)/"second"
            link.symlink_to(path)
            with self.assertRaises(FileExistsError):
                p.save_private(link,{})

    def test_private_directory(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{},clear=True):
            os.chmod(d,0o755)
            with self.assertRaises(p.Refused):
                p.save_private(Path(d)/"out",{})

if __name__ == "__main__":
    unittest.main()
