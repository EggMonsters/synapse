import unittest

from c14_cancellable_retry import CancellationToken, RetryPolicy, RetryRunner


class TestHiddenCancellableRetry(unittest.TestCase):
    def _assert_synced(self, runner: RetryRunner, receipt) -> None:
        rec = runner.get_record(receipt.job_id)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.status, receipt.status)
        self.assertEqual(rec.attempts, receipt.attempts)
        self.assertEqual(rec.error, receipt.error)
        self.assertEqual(rec.cancel_reason, receipt.cancel_reason)
        self.assertEqual(tuple(rec.attempt_records), receipt.attempt_records)

    def test_pre_cancelled_has_zero_attempts_sleeps_and_callbacks(self) -> None:
        sleeps: list[float] = []
        callbacks: list[tuple[int, float]] = []
        token = CancellationToken()
        token.cancel("shutdown")
        policy = RetryPolicy(max_attempts=5, base_delay=1.0)
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, d: callbacks.append((att, d)),
        )

        executed = []
        receipt = runner.run("j-pre", lambda att: executed.append(att), token=token)
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 0)
        self.assertEqual(receipt.cancel_reason, "shutdown")
        self.assertEqual(executed, [])
        self.assertEqual(sleeps, [])
        self.assertEqual(callbacks, [])
        self._assert_synced(runner, receipt)

    def test_cancel_during_attempt_prevents_sleep_retry_and_callback(self) -> None:
        sleeps: list[float] = []
        callbacks: list[int] = []
        token = CancellationToken()
        policy = RetryPolicy(max_attempts=4, base_delay=0.25)
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, d: callbacks.append(att),
        )
        attempts_seen: list[int] = []

        def task(attempt: int) -> None:
            attempts_seen.append(attempt)
            if attempt == 2:
                token.cancel("cancelled_on_second")
            raise TimeoutError(f"timeout {attempt}")

        receipt = runner.run("j-attempt-cancel", task, token=token)
        self.assertEqual(attempts_seen, [1, 2])
        self.assertEqual(sleeps, [0.25])
        self.assertEqual(callbacks, [1])
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 2)
        self.assertEqual(receipt.cancel_reason, "cancelled_on_second")
        self.assertEqual(len(receipt.attempt_records), 2)
        self._assert_synced(runner, receipt)

    def test_cancel_during_backoff_wait_stops_next_attempt(self) -> None:
        sleeps: list[float] = []
        callbacks: list[int] = []
        token = CancellationToken()

        def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            token.cancel("cancelled_in_wait")

        policy = RetryPolicy(max_attempts=4, base_delay=1.5, backoff_factor=2.0)
        runner = RetryRunner(
            policy=policy,
            sleeper=fake_sleep,
            on_retry=lambda att, exc, d: callbacks.append(att),
        )
        attempts_seen: list[int] = []

        def task(attempt: int) -> None:
            attempts_seen.append(attempt)
            raise ConnectionError("link down")

        receipt = runner.run("j-wait-cancel", task, token=token)
        self.assertEqual(attempts_seen, [1])
        self.assertEqual(sleeps, [1.5])
        self.assertEqual(callbacks, [1])
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 1)
        self.assertEqual(receipt.cancel_reason, "cancelled_in_wait")
        self._assert_synced(runner, receipt)

    def test_cancel_inside_on_retry_callback_skips_sleep(self) -> None:
        sleeps: list[float] = []
        token = CancellationToken()

        def on_retry(att: int, exc: BaseException, delay: float) -> None:
            token.cancel("vetoed_in_callback")

        policy = RetryPolicy(max_attempts=3, base_delay=2.0)
        runner = RetryRunner(policy=policy, sleeper=sleeps.append, on_retry=on_retry)

        def task(attempt: int) -> None:
            raise RuntimeError("boom")

        receipt = runner.run("j-cb-cancel", task, token=token)
        self.assertEqual(sleeps, [])
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 1)
        self.assertEqual(receipt.cancel_reason, "vetoed_in_callback")
        self._assert_synced(runner, receipt)

    def test_non_retryable_exception_aborts_without_sleep_or_callback(self) -> None:
        sleeps: list[float] = []
        callbacks: list[int] = []
        policy = RetryPolicy(
            max_attempts=5,
            base_delay=1.0,
            retryable_exceptions=(RuntimeError, TimeoutError),
        )
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, d: callbacks.append(att),
        )
        seen: list[int] = []

        def task(attempt: int) -> None:
            seen.append(attempt)
            raise KeyError("missing-config")

        receipt = runner.run("j-nonretry", task)
        self.assertEqual(seen, [1])
        self.assertEqual(sleeps, [])
        self.assertEqual(callbacks, [])
        self.assertEqual(receipt.status, "failed")
        self.assertEqual(receipt.attempts, 1)
        self.assertIn("KeyError", receipt.error or "")
        self._assert_synced(runner, receipt)

    def test_final_attempt_failure_does_not_sleep_or_fire_retry_callback(self) -> None:
        sleeps: list[float] = []
        callbacks: list[tuple[int, float]] = []
        policy = RetryPolicy(max_attempts=3, base_delay=0.5, backoff_factor=3.0)
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, d: callbacks.append((att, d)),
        )

        def always_fail(attempt: int) -> None:
            raise RuntimeError(f"fail #{attempt}")

        receipt = runner.run("j-exhaust", always_fail)
        self.assertEqual(receipt.status, "failed")
        self.assertEqual(receipt.attempts, 3)
        self.assertEqual(sleeps, [0.5, 1.5])
        self.assertEqual(callbacks, [(1, 0.5), (2, 1.5)])
        self.assertEqual(len(receipt.attempt_records), 3)
        self._assert_synced(runner, receipt)

    def test_immediate_success_has_zero_sleeps_and_one_attempt(self) -> None:
        sleeps: list[float] = []
        policy = RetryPolicy(max_attempts=3, base_delay=1.0)
        runner = RetryRunner(policy=policy, sleeper=sleeps.append)
        receipt = runner.run("j-ok", lambda attempt: attempt * 10)
        self.assertEqual(receipt.status, "succeeded")
        self.assertEqual(receipt.attempts, 1)
        self.assertEqual(receipt.result, 10)
        self.assertEqual(sleeps, [])
        self._assert_synced(runner, receipt)

    def test_token_idempotent_cancel_and_short_circuit_wait(self) -> None:
        token = CancellationToken()
        self.assertTrue(token.cancel("first"))
        self.assertFalse(token.cancel("second"))
        self.assertEqual(token.reason, "first")

        sleeps: list[float] = []
        self.assertTrue(token.wait(10.0, sleeper=sleeps.append))
        self.assertEqual(sleeps, [])

    def test_multiple_jobs_records_isolated_and_policy_validation(self) -> None:
        policy = RetryPolicy(max_attempts=2, base_delay=0.1)
        sleeps: list[float] = []
        runner = RetryRunner(policy=policy, sleeper=sleeps.append)

        r1 = runner.run("j1", lambda _: "done")
        tok2 = CancellationToken()
        tok2.cancel("stop-j2")
        r2 = runner.run("j2", lambda _: "never", token=tok2)

        self._assert_synced(runner, r1)
        self._assert_synced(runner, r2)
        self.assertEqual(set(runner.records.keys()), {"j1", "j2"})

        with self.assertRaises(ValueError):
            RetryPolicy(max_attempts=0)
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay=-0.5)
        with self.assertRaises(ValueError):
            RetryPolicy(backoff_factor=0.5)


if __name__ == "__main__":
    unittest.main()
