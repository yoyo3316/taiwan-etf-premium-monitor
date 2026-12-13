#!/usr/bin/env python3
"""Mock tests for launch_retry.py. No real OCI API calls.

Run:  python3 -m unittest discover -s oracle-retry/tests -v
"""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import launch_retry as lr  # noqa: E402


class FakeServiceError(Exception):
    def __init__(self, status, message="", code="", headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.headers = headers or {}


def resp(data):
    return SimpleNamespace(data=data)


def instance(id="ocid1.instance.oc1..aaaa1111bbbb2222", state="RUNNING",
             name="etf-monitor"):
    return SimpleNamespace(id=id, lifecycle_state=state, display_name=name)


class FakeCompute:
    """Scriptable mock: each launch pops the next scripted outcome."""

    def __init__(self, existing=None, launch_outcomes=None,
                 volumes=None, attachments=None):
        self.existing = list(existing or [])
        self.launch_outcomes = list(launch_outcomes or [])
        self.volumes = list(volumes or [])
        self.attachments = list(attachments or [])
        self.launch_calls = []      # (details, opc_retry_token)
        self.list_calls = 0

    def list_instances(self, compartment_id, **kwargs):
        self.list_calls += 1
        return resp(list(self.existing))

    def launch_instance(self, details, opc_retry_token=None):
        self.launch_calls.append((details, opc_retry_token))
        outcome = self.launch_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        # A successful launch makes the instance visible to list calls.
        self.existing.append(outcome)
        return resp(outcome)

    def list_boot_volumes(self, compartment_id, **kwargs):
        return resp(list(self.volumes))

    def list_boot_volume_attachments(self, compartment_id, **kwargs):
        return resp(list(self.attachments))


class LaunchRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.state = os.path.join(d, "state.json")
        self.log = os.path.join(d, "retry.log")
        self.token = os.path.join(d, "retry-token.json")
        self.pubkey = os.path.join(d, "etf-oracle.pub")
        with open(self.pubkey, "w", encoding="utf-8") as fh:
            fh.write("ssh-ed25519 AAAATESTKEY test@example\n")
        self.sleeps = []

    def runner(self, compute, spec=None):
        return lr.RetryRunner(
            compute=compute,
            details_factory=lambda ssh_key: {"ssh": ssh_key},
            sleep=self.sleeps.append,
            state_path=self.state, log_path=self.log,
            token_path=self.token, ssh_pubkey_path=self.pubkey,
            spec=spec)

    def read_log(self):
        with open(self.log, encoding="utf-8") as fh:
            return fh.read()

    # -- contract cases ---------------------------------------------------
    def test_capacity_exit2_no_inrun_retry_token_rotated(self):
        compute = FakeCompute(launch_outcomes=[
            FakeServiceError(500, "Out of host capacity.")])
        self.assertEqual(self.runner(compute).run(), 2)
        self.assertEqual(len(compute.launch_calls), 1)  # no hammering
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(os.path.exists(self.token))  # rotated
        self.assertIn("capacity", self.read_log())

    def test_429_backoff_then_success_same_token(self):
        compute = FakeCompute(launch_outcomes=[
            FakeServiceError(429, "Too many requests",
                             headers={"retry-after": "7"}),
            instance()])
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(self.sleeps, [7.0])  # Retry-After honoured
        tokens = [t for _, t in compute.launch_calls]
        self.assertEqual(len(tokens), 2)
        self.assertTrue(tokens[0])
        self.assertEqual(tokens[0], tokens[1])  # stable per logical create
        self.assertTrue(os.path.exists(self.state))

    def test_5xx_backoff_exponential_then_exit2_keeps_token(self):
        compute = FakeCompute(launch_outcomes=[
            FakeServiceError(503, "Service unavailable")] * 3)
        self.assertEqual(self.runner(compute).run(), 2)
        self.assertEqual(len(compute.launch_calls), lr.MAX_ATTEMPTS)
        self.assertEqual(self.sleeps, [2.0, 4.0])
        self.assertTrue(os.path.exists(self.token))  # reused next schedule
        tokens = {t for _, t in compute.launch_calls}
        self.assertEqual(len(tokens), 1)

    def test_success_exit0_writes_state_and_log(self):
        compute = FakeCompute(launch_outcomes=[instance(state="PROVISIONING")])
        self.assertEqual(self.runner(compute).run(), 0)
        with open(self.state, encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["state"], "PROVISIONING")
        self.assertEqual(state["shape"], "VM.Standard.A1.Flex")
        self.assertIn("launched_at", state)
        self.assertEqual(oct(os.stat(self.state).st_mode)[-3:], "600")
        log = self.read_log()
        self.assertIn("LAUNCHED", log)
        self.assertNotIn("AAAATESTKEY", log)       # no key material
        token = compute.launch_calls[0][1]
        self.assertNotIn(token, log)                # no raw retry token

    def test_existing_exit0_no_duplicate_launch(self):
        compute = FakeCompute(existing=[instance()])
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(compute.launch_calls, [])
        with open(self.state, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["found_existing"])

    def test_terminated_existing_does_not_block_launch(self):
        compute = FakeCompute(
            existing=[instance(state="TERMINATED")],
            launch_outcomes=[instance(id="ocid1.instance.oc1..new9999")])
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(len(compute.launch_calls), 1)

    def test_lost_response_found_by_name_in_same_run(self):
        # Launch raises a connection error (no status) but the server
        # did create the instance; the same-name re-check must find it
        # instead of launching a second one.
        compute = FakeCompute(launch_outcomes=[ConnectionError("timed out")])
        original_launch = compute.launch_instance

        def launch_then_timeout(details, opc_retry_token=None):
            compute.existing.append(instance())
            return original_launch(details, opc_retry_token=opc_retry_token)

        compute.launch_instance = launch_then_timeout
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(len(compute.launch_calls), 1)
        with open(self.state, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["found_after_lost_response"])

    def test_lost_response_found_on_next_run_by_name(self):
        # Run 1: timeout, instance not yet visible -> exit 2, token kept.
        compute = FakeCompute(launch_outcomes=[ConnectionError("timed out")] * 3)
        self.assertEqual(self.runner(compute).run(), 2)
        first_token = compute.launch_calls[0][1]
        # Run 2: the instance from run 1 is now visible by name.
        compute2 = FakeCompute(existing=[instance()])
        self.assertEqual(self.runner(compute2).run(), 0)
        self.assertEqual(compute2.launch_calls, [])  # no duplicate
        self.assertTrue(first_token)

    def test_state_file_short_circuits(self):
        with open(self.state, "w", encoding="utf-8") as fh:
            json.dump({"instance_id": "ocid1.instance.oc1..x", "state": "RUNNING"}, fh)
        compute = FakeCompute()
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(compute.list_calls, 0)
        self.assertEqual(compute.launch_calls, [])

    def test_corrupt_state_falls_through_to_name_check(self):
        with open(self.state, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        compute = FakeCompute(existing=[instance()])
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(compute.launch_calls, [])

    # -- whitelist ---------------------------------------------------------
    def test_whitelist_blocks_bad_shape(self):
        compute = FakeCompute(launch_outcomes=[instance()])
        rc = self.runner(compute, spec={"shape": "VM.Standard.E4.Flex"}).run()
        self.assertEqual(rc, 1)
        self.assertEqual(compute.launch_calls, [])
        self.assertEqual(compute.list_calls, 0)  # blocked before any API use

    def test_whitelist_blocks_oversized_spec(self):
        for spec in ({"ocpus": 4}, {"memory_gbs": 24},
                     {"boot_volume_gbs": 200}, {"assign_public_ip": False}):
            with self.subTest(spec=spec):
                compute = FakeCompute(launch_outcomes=[instance()])
                self.assertEqual(self.runner(compute, spec=spec).run(), 1)
                self.assertEqual(compute.launch_calls, [])

    def test_validate_spec_accepts_fixed_spec(self):
        self.assertTrue(lr.validate_spec())

    # -- orphan volumes -----------------------------------------------------
    def test_orphan_boot_volume_warned_not_deleted(self):
        orphan = SimpleNamespace(
            id="ocid1.bootvolume.oc1..orphan1234", lifecycle_state="AVAILABLE")
        attached = SimpleNamespace(
            id="ocid1.bootvolume.oc1..attached99", lifecycle_state="AVAILABLE")
        compute = FakeCompute(
            launch_outcomes=[instance()],
            volumes=[orphan, attached],
            attachments=[SimpleNamespace(
                boot_volume_id=attached.id, lifecycle_state="ATTACHED")])
        self.assertEqual(self.runner(compute).run(), 0)
        log = self.read_log()
        self.assertIn("WARNING: 1 unattached boot volume", log)
        self.assertIn("NOT auto-deleted", log)
        self.assertNotIn(orphan.id, log)  # full OCID not logged

    # -- other errors --------------------------------------------------------
    def test_fatal_4xx_exit1(self):
        compute = FakeCompute(launch_outcomes=[
            FakeServiceError(400, "Invalid parameter", code="InvalidParameter")])
        self.assertEqual(self.runner(compute).run(), 1)
        self.assertEqual(len(compute.launch_calls), 1)

    def test_missing_ssh_key_exit1(self):
        os.unlink(self.pubkey)
        compute = FakeCompute()
        self.assertEqual(self.runner(compute).run(), 1)
        self.assertEqual(compute.launch_calls, [])


if __name__ == "__main__":
    unittest.main()
