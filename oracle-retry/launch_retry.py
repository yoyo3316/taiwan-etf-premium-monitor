#!/usr/bin/env python3
"""Retry launching the Always Free A1 instance until capacity is available.

Contract (unchanged; the scheduler depends on it):
  exit 0 = instance exists or was launched (state.json written)
  exit 2 = out of capacity or transient failure (retry on next schedule)
  exit 1 = other error (human attention; do not blindly retry)

Safety properties:
  * Single-runner file lock (state.json.lock, flock): a second
    concurrent run exits 2 without any API call, so overlapping
    scheduler invocations cannot both pass the same-name check and
    launch duplicates with different retry tokens.
  * Same-name check before every launch attempt, and again after any
    launch whose response was lost (timeout/connection error): if the
    server actually created the instance, the next check finds it by
    display name instead of creating a duplicate.
  * opc-retry-token: one stable token per logical creation. The token
    is persisted (retry-token.json, mode 600) and reused while the
    outcome is unknown (timeout, 429, 5xx) so OCI can deduplicate a
    retried request; it is rotated after a definitive capacity refusal
    and discarded on success/existing-instance. Tokens older than
    TOKEN_TTL_SECONDS are regenerated (a stale token must not replay
    an ancient request).
  * 429 / non-capacity 5xx / network errors: bounded in-run retries
    (MAX_ATTEMPTS, exponential backoff honouring Retry-After), then
    exit 2 and let the scheduler interval take over. Capacity errors
    exit 2 immediately without in-run retries (hammering a full AD
    helps nobody).
  * Free-tier whitelist assertion before any API mutation: shape must
    be exactly VM.Standard.A1.Flex with <=1 OCPU, <=2 GB RAM and
    <=50 GB boot volume (the fixed spec below). Anything else exits 1
    without creating anything, so a config typo cannot create a
    billable instance.
  * After success, unattached boot volumes are listed and logged as a
    warning (possible orphans from failed launches). Nothing is ever
    deleted automatically.
  * retry.log records every attempt outcome. Secrets are never logged:
    no SSH key material, no API credentials, no raw retry token
    (only a short hash fingerprint), OCIDs are truncated.

Spec is fixed: A1.Flex 1 OCPU / 2 GB, 50 GB boot, public subnet,
public IP, Ubuntu 24.04 aarch64, Osaka (ap-osaka-1).
"""
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE_DIR, "state.json")
LOG = os.path.join(BASE_DIR, "retry.log")
TOKEN_FILE = os.path.join(BASE_DIR, "retry-token.json")
SSH_PUBKEY = os.path.expanduser("~/.ssh/etf-oracle.pub")

TENANCY = "ocid1.tenancy.oc1..aaaaaaaarylozx2vttoeje76g4osk7qgp4ekf7c5vqeh273nxxggwynowbma"
AD = "sdvK:AP-OSAKA-1-AD-1"
SUBNET = "ocid1.subnet.oc1.ap-osaka-1.aaaaaaaahtguuqu7kox3efb3q422l3fzz6rg5ddwegwfbu4kbiddxrlf76lq"
IMAGE = "ocid1.image.oc1.ap-osaka-1.aaaaaaaak3n67s4iohm2uypglklk2kdy372zheoxdnirhm3tvmlegb5zn55a"  # Canonical Ubuntu 24.04 aarch64 2026.11.05

DISPLAY_NAME = "etf-monitor"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 1
MEMORY_GBS = 2
BOOT_VOLUME_GBS = 50
ASSIGN_PUBLIC_IP = True

# Free-tier whitelist ceilings for THIS deployment (not Oracle's total
# Always Free allowance): creating anything bigger is a bug, not a plan.
MAX_OCPUS = 1
MAX_MEMORY_GBS = 2
MAX_BOOT_VOLUME_GBS = 50
ALLOWED_SHAPES = frozenset({"VM.Standard.A1.Flex"})

MAX_ATTEMPTS = 3            # in-run attempts for 429/5xx/network only
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 30.0
TOKEN_TTL_SECONDS = 24 * 3600

_OCID_RE = re.compile(r"ocid1\.[A-Za-z0-9_.-]+")


def _now():
    return datetime.now(timezone(timedelta(hours=8)))


def _sanitize(text):
    """Strip OCIDs and cap length so logs never carry identifiers/secrets."""
    return _OCID_RE.sub("ocid1.<redacted>", str(text))[:300]


def _short_id(value):
    text = str(value or "")
    return ("…" + text[-8:]) if len(text) > 8 else text


class WhitelistError(ValueError):
    pass


def validate_spec(shape=SHAPE, ocpus=OCPUS, memory_gbs=MEMORY_GBS,
                  boot_volume_gbs=BOOT_VOLUME_GBS,
                  assign_public_ip=ASSIGN_PUBLIC_IP):
    """Assert the launch spec stays inside the free-tier whitelist.

    Raises WhitelistError on any violation; callers must exit 1 and
    create nothing.
    """
    if shape not in ALLOWED_SHAPES:
        raise WhitelistError(f"shape {shape!r} not in free whitelist {sorted(ALLOWED_SHAPES)}")
    if not (0 < ocpus <= MAX_OCPUS):
        raise WhitelistError(f"ocpus={ocpus} exceeds whitelist max {MAX_OCPUS}")
    if not (0 < memory_gbs <= MAX_MEMORY_GBS):
        raise WhitelistError(f"memory_gbs={memory_gbs} exceeds whitelist max {MAX_MEMORY_GBS}")
    if not (0 < boot_volume_gbs <= MAX_BOOT_VOLUME_GBS):
        raise WhitelistError(
            f"boot_volume_gbs={boot_volume_gbs} exceeds whitelist max {MAX_BOOT_VOLUME_GBS}")
    if assign_public_ip is not True:
        raise WhitelistError("assign_public_ip must be True for this deployment")
    return True


class RetryRunner:
    """One scheduled run. Dependencies are injectable for mock tests."""

    def __init__(self, compute=None, details_factory=None, sleep=time.sleep,
                 state_path=STATE, log_path=LOG, token_path=TOKEN_FILE,
                 ssh_pubkey_path=SSH_PUBKEY, spec=None, lock_path=None):
        self._compute = compute
        self._details_factory = details_factory
        self.sleep = sleep
        self.state_path = state_path
        self.log_path = log_path
        self.token_path = token_path
        self.ssh_pubkey_path = ssh_pubkey_path
        self.spec = dict(spec or {})
        self.lock_path = lock_path or (self.state_path + ".lock")

    # -- logging / state -------------------------------------------------
    def log(self, msg):
        line = f"{_now().isoformat()} {_sanitize(msg)}"
        print(line)
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass  # stdout still carries the record; never crash on logging

    def _write_json_atomic(self, path, payload):
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def write_state(self, instance_id, state, extra=None):
        payload = {"instance_id": instance_id, "state": state,
                   "shape": SHAPE, "ocpus": OCPUS, "memory_gbs": MEMORY_GBS,
                   "boot_volume_gbs": BOOT_VOLUME_GBS,
                   "recorded_at": datetime.now(timezone.utc).isoformat()}
        if extra:
            payload.update(extra)
        self._write_json_atomic(self.state_path, payload)

    def read_state(self):
        """Return parsed state dict, or None if absent/corrupt."""
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) and data.get("instance_id") else None
        except (OSError, ValueError):
            return None

    # -- retry token ------------------------------------------------------
    def load_or_create_token(self):
        now = time.time()
        try:
            with open(self.token_path, encoding="utf-8") as fh:
                data = json.load(fh)
            token = data["token"]
            created = float(data["created_at_epoch"])
            if token and now - created <= TOKEN_TTL_SECONDS:
                return token
            self.log("retry token expired; generating a fresh one")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        token = str(uuid.uuid4())
        self._write_json_atomic(
            self.token_path, {"token": token, "created_at_epoch": now})
        return token

    def discard_token(self, why):
        try:
            os.unlink(self.token_path)
            self.log(f"retry token discarded ({why})")
        except OSError:
            pass

    # -- OCI plumbing -----------------------------------------------------
    def compute(self):
        if self._compute is None:
            import oci  # lazy: module must import without the SDK for tests
            cfg = oci.config.from_file()
            self._compute = oci.core.ComputeClient(cfg)
        return self._compute

    def build_details(self, ssh_key):
        if self._details_factory is not None:
            return self._details_factory(ssh_key)
        import oci
        return oci.core.models.LaunchInstanceDetails(
            compartment_id=TENANCY,
            availability_domain=AD,
            display_name=DISPLAY_NAME,
            shape=SHAPE,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=OCPUS, memory_in_gbs=MEMORY_GBS),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                source_type="image", image_id=IMAGE,
                boot_volume_size_in_gbs=BOOT_VOLUME_GBS),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=SUBNET, assign_public_ip=ASSIGN_PUBLIC_IP,
                assign_private_dns_record=True),
            metadata={"ssh_authorized_keys": ssh_key},
        )

    @staticmethod
    def _list_all(call, *args, **kwargs):
        """List all pages. Real OCI responses carry .next_page; follow it
        via the page= kwarg. Mock responses without next_page return in
        one pass, so unit tests need no SDK."""
        items = []
        page = None
        while True:
            if page:
                response = call(*args, page=page, **kwargs)
            else:
                response = call(*args, **kwargs)
            items.extend(response.data or [])
            page = getattr(response, "next_page", None)
            if not page:
                return items

    def find_existing(self):
        instances = self._list_all(self.compute().list_instances, TENANCY)
        return [i for i in instances
                if i.display_name == DISPLAY_NAME
                and i.lifecycle_state not in ("TERMINATED", "TERMINATING")]

    def warn_orphan_boot_volumes(self):
        """Log unattached AVAILABLE boot volumes; never delete anything."""
        try:
            volumes = self._list_all(
                self.compute().list_boot_volumes, TENANCY,
                availability_domain=AD)
            attachments = self._list_all(
                self.compute().list_boot_volume_attachments, TENANCY,
                availability_domain=AD)
        except Exception as exc:  # warning path must not fail the run
            self.log(f"orphan boot-volume check skipped ({type(exc).__name__})")
            return
        attached = {a.boot_volume_id for a in attachments
                    if getattr(a, "lifecycle_state", "") not in ("DETACHED",)}
        orphans = [v for v in volumes
                   if v.id not in attached
                   and getattr(v, "lifecycle_state", "") == "AVAILABLE"]
        if orphans:
            ids = ", ".join(_short_id(v.id) for v in orphans)
            self.log(f"WARNING: {len(orphans)} unattached boot volume(s) "
                     f"in {AD} (possible orphans, NOT auto-deleted): {ids}")
        else:
            self.log("orphan boot-volume check: none unattached")

    # -- error classification ---------------------------------------------
    @staticmethod
    def classify(exc):
        """Return (kind, retry_after_seconds).

        kind: capacity | rate_limited | transient | fatal
        """
        status = getattr(exc, "status", None)
        message = (getattr(exc, "message", None) or str(exc) or "").lower()
        code = (getattr(exc, "code", None) or "").lower()
        if status is None:
            # No HTTP status: connection/timeout. Outcome unknown; the
            # same-name check + stable retry token make retrying safe.
            return "transient", None
        if "capacity" in message or "outofcapacity" in code.replace("_", "") \
                or "out of host capacity" in message:
            return "capacity", None
        if status == 429:
            retry_after = None
            headers = getattr(exc, "headers", None) or {}
            try:
                retry_after = float(headers.get("retry-after")
                                    or headers.get("Retry-After"))
            except (TypeError, ValueError):
                retry_after = None
            return "rate_limited", retry_after
        if 500 <= status <= 599:
            return "transient", None
        return "fatal", None

    def backoff(self, attempt, retry_after=None):
        delay = retry_after if retry_after else BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
        delay = max(0.0, min(float(delay), BACKOFF_CAP_SECONDS))
        self.log(f"backing off {delay:.1f}s before next attempt")
        self.sleep(delay)

    # -- main flow ----------------------------------------------------------
    def run(self):
        # Hold an exclusive flock for the whole run. The lock file lives
        # next to state.json; the fd is released on process exit, so a
        # crashed run never wedges the scheduler.
        try:
            lock_fh = open(self.lock_path, "a+", encoding="utf-8")
        except OSError as exc:
            self.log(f"cannot open lock file {self.lock_path}: {exc}")
            return 1
        try:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.log("another launch_retry run holds the lock; "
                         "exiting 2 for the next schedule")
                return 2
            return self._run_locked()
        finally:
            lock_fh.close()

    def _run_locked(self):
        # Whitelist first: a bad spec must not even reach the API.
        try:
            validate_spec(**self.spec)
        except WhitelistError as exc:
            self.log(f"WHITELIST BLOCK: {exc}; nothing created")
            return 1

        state = self.read_state()
        if state:
            self.log("state file exists with instance "
                     f"{_short_id(state['instance_id'])}; already launched, nothing to do")
            return 0
        if os.path.exists(self.state_path):
            self.log("state file exists but is unreadable/corrupt; "
                     "falling through to same-name check")

        try:
            existing = self.find_existing()
        except Exception as exc:
            kind, _ = self.classify(exc)
            self.log(f"list_instances failed ({kind}): "
                     f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
            return 2 if kind in ("capacity", "rate_limited", "transient") else 1
        if existing:
            if len(existing) > 1:
                self.log(f"WARNING: {len(existing)} instances already "
                         f"named {DISPLAY_NAME}; not creating another, "
                         "manual cleanup required")
            inst = existing[0]
            self.log(f"existing instance {_short_id(inst.id)} "
                     f"state={inst.lifecycle_state}; not creating another")
            self.write_state(inst.id, inst.lifecycle_state, {"found_existing": True})
            self.discard_token("instance already exists")
            self.warn_orphan_boot_volumes()
            return 0

        try:
            with open(self.ssh_pubkey_path, encoding="utf-8") as fh:
                ssh_key = fh.read().strip()
        except OSError as exc:
            self.log(f"cannot read SSH public key {self.ssh_pubkey_path}: {exc}")
            return 1
        if not ssh_key:
            self.log("SSH public key file is empty; nothing created")
            return 1

        token = self.load_or_create_token()
        token_fp = hashlib.sha256(token.encode()).hexdigest()[:8]
        details = self.build_details(ssh_key)

        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.log(f"launch attempt {attempt}/{MAX_ATTEMPTS} "
                     f"shape={SHAPE} {OCPUS}OCPU/{MEMORY_GBS}GB "
                     f"boot={BOOT_VOLUME_GBS}GB retry-token-fp={token_fp}")
            try:
                inst = self.compute().launch_instance(
                    details, opc_retry_token=token).data
            except Exception as exc:
                kind, retry_after = self.classify(exc)
                status = getattr(exc, "status", None)
                self.log(f"attempt {attempt} result: {kind} "
                         f"status={status} {type(exc).__name__}: "
                         f"{getattr(exc, 'message', exc)}")
                if kind == "capacity":
                    # Definitive refusal: rotate token for the next
                    # scheduled run, exit 2 immediately.
                    self.discard_token("capacity refusal is definitive")
                    return 2
                if kind == "fatal":
                    return 1
                # rate_limited / transient: outcome may be unknown.
                # Before retrying the launch, re-check by name in case
                # the server created it but the response was lost.
                try:
                    existing = self.find_existing()
                except Exception:
                    existing = []
                if existing:
                    inst = existing[0]
                    self.log("response was lost but instance exists: "
                             f"{_short_id(inst.id)} state={inst.lifecycle_state}")
                    self.write_state(inst.id, inst.lifecycle_state,
                                     {"found_after_lost_response": True})
                    self.discard_token("instance found after lost response")
                    self.warn_orphan_boot_volumes()
                    return 0
                if attempt < MAX_ATTEMPTS:
                    self.backoff(attempt, retry_after)
                    continue
                self.log("transient failure persists; keeping retry token "
                         "for next scheduled run")
                return 2
            # Success
            self.log(f"attempt {attempt} result: LAUNCHED "
                     f"instance {_short_id(inst.id)} state={inst.lifecycle_state}")
            self.write_state(inst.id, inst.lifecycle_state,
                             {"launched_at": datetime.now(timezone.utc).isoformat()})
            self.discard_token("launch succeeded")
            self.warn_orphan_boot_volumes()
            return 0
        return 2  # unreachable; loop always returns


def main():
    return RetryRunner().run()


if __name__ == "__main__":
    sys.exit(main())
