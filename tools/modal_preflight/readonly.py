"""Modal access-only probe. No job or mutation verbs. Exit 2 means NO_SUBMIT."""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

PIN = "1.7.1"
AUTH_KEYS = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
URL = "https://api.modal.com"  # no arbitrary host, proxies or config overrides
MAX_BYTES = 128 * 1024
MONEY = re.compile(r"-?(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,18})?(?:[eE][+-]?[0-9]{1,2})?\Z")
DIRECT = "https://modal.com/settings/usage"


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def base_status(cycle):
    return {"schema": "modal-readonly/v1", "cycle_utc": cycle, "observed_at_utc": timestamp(),
            "decision": "NO_SUBMIT", "workload_submitted": False,
            "summary": "not_checked", "pricing_rates": "not_checked",
            "applicable_unspent_credits_usd": None, "credit_expiry": None,
            "net_workspace_spend_limit_usd": None, "gross_usage_limit_usd": None,
            "gpu_entitlement": None, "gpu_available_now": None,
            "private_destination_verified": None, "account_settings": DIRECT}


def no_duplicate_keys(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("duplicate key")
        d[k] = v
    return d


def parsed(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("unsupported payload")
    d = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys)
    if type(d) is not dict:
        raise ValueError("expected object")
    return d


def amount(x, *, allow_negative=False):
    if not isinstance(x, str) or not MONEY.fullmatch(x) or (x.startswith("-") and not allow_negative):
        raise ValueError("unsupported amount")
    v = Decimal(x)
    if v.adjusted() > 15 or v.as_tuple().exponent < -18:
        raise ValueError("unsupported precision")
    return format(v, 'f')


def summary(raw):
    d = parsed(raw)
    if not isinstance(d.get("adjustments"), dict) or not isinstance(d.get("metered_cost_breakdown"), dict):
        raise ValueError("missing documented breakdowns")
    # Do not persist/read individual app identifiers, breakdowns or free-text fields.
    return {"metered_cost_usd": amount(d.get("metered_cost")),
            "billed_cost_usd": amount(d.get("billed_cost"), allow_negative=True)}


def rates(raw):
    d = parsed(raw)
    if not d or len(d) > 512:
        raise ValueError("no supported price table")
    # Catalog rows are NOT evidence of available GPU or of remaining quota.
    clean = {}
    for key, val in d.items():
        if not re.fullmatch(r"[A-Za-z0-9_.:/ -]{1,120}", key):
            raise ValueError("unknown pricing key shape")
        clean[key] = amount(val)
    return {"rate_rows_returned": len(d), "provider_rates_original_units": clean}


def environment():
    # Only credentials supplied to THIS process by its trusted operator.
    # Do not fetch GitHub secrets, read profiles, inherit conditional server URLs,
    # proxy variables, PYTHONPATH, loader flags, logger overrides or certificate overrides.
    if not all(os.environ.get(k) for k in AUTH_KEYS):
        return None
    return {**{k: os.environ[k] for k in AUTH_KEYS}, "MODAL_CONFIG_PATH": os.devnull,
            "MODAL_SERVER_URL": URL, "PATH": os.defpath, "HOME": "/nonexistent",
            "NO_COLOR": "1", "LANG": "C.UTF-8"}


def query(args, env, parse):
    import threading
    try:
        with subprocess.Popen([sys.executable, "-I", "-B", "-m", "modal", "billing", *args],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as p:
            # Do not collect or log unbounded CLI output; kill on timeout even
            # when a stuck child stops writing to its pipe.
            timer = threading.Timer(25, p.kill)
            timer.start()
            try:
                raw = p.stdout.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    p.kill()
                    return "unrecognised_response", None
                if p.wait() != 0:
                    return "request_failed_or_timed_out", None
                return "confirmed_read", parse(raw)
            finally:
                timer.cancel()
                timer.join()
    except (OSError, ValueError, RecursionError):
        return "unrecognised_or_unavailable", None


def private_file(path, facts):
    # Opt-in only, no public artifact or stdout with amounts. The operator
    # must choose a new file under their own 0700 directory outside the repo.
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        raise ValueError("private export disabled on CI")
    path = Path(path).absolute()
    if (path.is_relative_to(Path.cwd()) or path.parent.resolve() != path.parent
            or any((p / ".git").exists() for p in path.parents)):
        raise ValueError("choose private directory outside cwd with no symlinks")
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("private directory required")
        import secrets
        tmp = ".modal-read-" + secrets.token_hex(16)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(out, "w", encoding="utf-8") as w:
                json.dump(facts, w, sort_keys=True)
                w.write("\n")
                w.flush()
                os.fsync(w.fileno())
            # Atomic non-replacing publication of completed, mode-0600 receipt.
            os.link(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            os.unlink(tmp, dir_fd=fd)
    finally:
        os.close(fd)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--read-only", action="store_true", help="issue two read-only billing queries; never submit")
    ap.add_argument("--private-receipt", metavar="NEW_FILE", help="local only; outside cwd, existing 0700 parent")
    a = ap.parse_args(argv)
    cycle = datetime.now(timezone.utc).strftime("%Y-%m")
    s = base_status(cycle)
    details = {}
    if not a.read_only:
        s["connection"] = "not_requested"
    elif not (env := environment()):
        s["connection"] = "no_credentials_in_this_process"
    else:
        try:
            version = metadata.version("modal")
        except metadata.PackageNotFoundError:
            version = None
        if version != PIN:
            s["connection"] = "reviewed_sdk_not_installed"
        else:
            s["connection"] = "read_attempted"
            s["summary"], total = query(["summary", "--for", cycle, "--json"], env, summary)
            s["pricing_rates"], count = query(["rates", "--json"], env, rates)
            if total is not None:
                details.update(total)
            if count is not None:
                details.update(count)
    if a.private_receipt:
        try:
            private_file(a.private_receipt, {**s, **details})
            s["private_export"] = "saved"
        except (ValueError, OSError):
            s["private_export"] = "refused_or_failed"
    print(json.dumps(s, sort_keys=True))
    return 2


if __name__ == "__main__":
    sys.exit(main())
