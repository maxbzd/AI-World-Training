"""Kaggle GPU quota observation. No notebook, session, pricing or billing mutations."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HOST_RPC = "https://api.kaggle.com/v1/kernels.KernelsApiService/GetAcceleratorQuotaStatistics"
LIMIT = 32768
DURATION = re.compile(r"(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,9}))?s", re.ASCII)
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", re.ASCII)


class Refused(Exception):
    """Static categories only. Provider output never becomes an error message."""


def pairs(items):
    result = {}
    for k, v in items:
        if k in result:
            raise Refused("malformed_response")
        result[k] = v
    return result


def duration(raw):
    if raw is None:
        return None
    m = DURATION.fullmatch(raw) if type(raw) is str else None
    if not m:
        raise Refused("invalid_duration")
    return int(m[1]) * 10**9 + int((m[2] or "").ljust(9, "0"))


def utc(raw):
    if raw is None:
        return None
    if not isinstance(raw, str) or not UTC.fullmatch(raw):
        raise Refused("invalid_reset_time")
    try:
        return datetime.fromisoformat(raw[:-1] + "+00:00")
    except ValueError:
        raise Refused("invalid_reset_time") from None


def decode(body, now):
    if not 0 < len(body) <= LIMIT:
        raise Refused("response_size")
    def bad_const(_):
        raise Refused("malformed_response")
    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=pairs, parse_constant=bad_const)
    except (UnicodeError, ValueError, RecursionError):
        raise Refused("malformed_response") from None
    if type(obj) is not dict or any(k in obj for k in ("code","error","message","errors")):
        raise Refused("unexpected_response")
    gpu = obj.get("gpuQuota")
    if type(gpu) is not dict:
        raise Refused("gpu_quota_not_returned")
    keys = ("totalTimeAllowed", "timeUsed", "timeReserved")
    nums = [duration(gpu.get(k)) for k in keys]
    pay = gpu.get("isPayToScaleEnabled")
    if pay is not None and type(pay) is not bool:
        raise Refused("invalid_pay_to_scale")
    reset = utc(obj.get("quotaRefreshTime"))
    fresh = reset > now if reset else None
    ns = None
    if None not in nums:
        ns = nums[0] - nums[1] - nums[2]
        if ns < 0:
            raise Refused("inconsistent_snapshot")
    if fresh is None:
        quota_status = "unknown_window"
    elif not fresh:
        quota_status = "stale_window"
    elif ns is None:
        quota_status = "incomplete_durations"
    else:
        quota_status = "observed"

    return {
        "schema": 2, "source": HOST_RPC, "observed_utc": now.isoformat(),
        "read_status": "quota_response_received", "quota_status": quota_status,
        "cost_status": "unverified",
        "window_reset_utc": reset.isoformat() if reset else None,
        "window_reset_in_future": fresh,
        "total_ns": nums[0], "used_ns": nums[1], "reserved_ns": nums[2],
        "remaining_seconds_floor": ns // 10**9 if quota_status == "observed" else None,
        "pay_to_scale_enabled_reported": pay,
        "gpu_models_available": None, "device_count": None,
        "effective_server_timeout_seconds": None, "private_destination_verified": None,
        "version_to_cancellable_session_verified": None, "price_usd": None,
        "launch_authorized": False,
    }


def curl_args():
    # curl imports the token internally: no shell interpolation, secret in argv, redirect,
    # proxy, retry, raw response in logs, or runtime-selected host/path. The first flag
    # suppresses .curlrc and -f rejects unsuccessful HTTP codes (also check exactly 200).
    return ["/usr/bin/curl", "-q", "--silent", "--fail", "--noproxy", "*", "--proto", "=https",
            "--connect-timeout", "4", "--max-time", "15", "--max-filesize", str(LIMIT),
            "--variable", "%KAGGLE_API_TOKEN", "--expand-header", "Authorization: Bearer {{KAGGLE_API_TOKEN}}",
            "--header", "Content-Type: application/json", "--header", "Accept-Encoding: identity",
            "--data-binary", "{}", "--write-out", "\n%{response_code}\n%{content_type}", HOST_RPC]


def read_live():
    if "KAGGLE_API_TOKEN" not in os.environ:
        raise Refused("auth_channel_missing")
    try:
        # Keep the child free of tracing, TLS overrides, key logs and arbitrary user config.
        # Only the trusted child receives the service credential; no value is returned/read
        # by a human/agent or included in argv, report, logs or exception text.
        proc = subprocess.run(curl_args(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=18, check=False,
                              env={"KAGGLE_API_TOKEN": os.environ["KAGGLE_API_TOKEN"], "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("read_unavailable") from None
    if proc.returncode:
        raise Refused("read_unavailable")
    return decode_http(proc.stdout, datetime.now(timezone.utc))


def decode_http(wire, now):
    parts = wire.rsplit(b"\n", 2)
    if len(parts) != 3 or parts[1] != b"200" or parts[2].split(b";")[0].strip().lower() != b"application/json":
        raise Refused("unexpected_http_response")
    return decode(parts[0], now)


def save_private(path, data):
    # Refuse public automation channels in any CI, even for an otherwise valid response.
    if any(k in os.environ for k in ("GITHUB_ACTIONS", "CI")):
        raise Refused("private_sink_unavailable")
    p = Path(path)
    # Private one-user directory; reject symlinks and never overwrite a prior observation.
    parent = p.parent
    st = parent.stat()
    if parent.resolve() != parent.absolute() or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise Refused("private_directory_required")
    payload = (json.dumps(data, ensure_ascii=True, allow_nan=False, sort_keys=True) + "\n").encode()
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        p.unlink(missing_ok=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--public-status", action="store_true", help="No account data returned.")
    modes.add_argument("--private-report", metavar="NEW_FILE", help="Local trusted directory (0700), never CI.")
    args = parser.parse_args(argv)
    try:
        if args.private_report and any(k in os.environ for k in ("GITHUB_ACTIONS","CI")):
            raise Refused("private_sink_unavailable")
        report = read_live()
        if args.private_report:
            save_private(args.private_report, report)
        print("Read-only observation completed; no compute or launch authorization.")
        return 0
    except (Refused, OSError):
        # Same generic status in public for 3xx, 4xx, TLS failure, malformed quota, etc.
        print("Read-only observation unavailable; no compute or launch authorization.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
