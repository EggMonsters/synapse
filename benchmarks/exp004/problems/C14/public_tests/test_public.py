import unittest

from c14_cancellable_retry import CancellationToken, RetryPolicy, RetryRunner


class TestPublicCancellableRetry(unittest.TestCase):
    def test_retries_until_success_and_syncs_record(self) -> None:
        sleeps: list[float] = []
        policy = RetryPolicy(max_attempts=3, base_delay=0.5, backoff_factor=2.0)
        runner = RetryRunner(policy=policy, sleeper=sleeps.append)

        def flaky(attempt: int) -> str:
            if attempt < 3:
                raise RuntimeError(f"transient {attempt}")
            return "ok"

        receipt = runner.run("job-1", flaky)
        self.assertEqual(receipt.status, "succeeded")
        self.assertEqual(receipt.attempts, 3)
        self.assertEqual(receipt.result, "ok")
        self.assertEqual(sleeps, [0.5, 1.0])

        record = runner.get_record("job-1")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.status, receipt.status)
        self.assertEqual(record.attempts, receipt.attempts)

    def test_pre_cancelled_token_runs_nothing(self) -> None:
        sleeps: list[float] = []
        retries: list[int] = []
        calls = 0

        policy = RetryPolicy(max_attempts=3, base_delay=1.0)
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, delay: retries.append(att),
        )
        token = CancellationToken()
        token.cancel("abort_before_start")

        def task(attempt: int) -> str:
            nonlocal calls
            calls += 1
            return "never"

        receipt = runner.run("job-pre", task, token=token)
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 0)
        self.assertEqual(receipt.cancel_reason, "abort_before_start")
        self.assertEqual(calls, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(retries, [])

        record = runner.get_record("job-pre")
        assert record is not None
        self.assertEqual(record.status, "cancelled")
        self.assertEqual(record.attempts, 0)

    def test_non_retryable_error_stops_immediately(self) -> None:
        sleeps: list[float] = []
        policy = RetryPolicy(
            max_attempts=4,
            base_delay=1.0,
            retryable_exceptions=(RuntimeError,),
        )
        runner = RetryRunner(policy=policy, sleeper=sleeps.append)

        def bad_input(attempt: int) -> None:
            raise ValueError("invalid payload")

        receipt = runner.run("job-val", bad_input)
        self.assertEqual(receipt.status, "failed")
        self.assertEqual(receipt.attempts, 1)
        self.assertEqual(sleeps, [])

    def test_cancel_during_attempt_stops_without_sleep_or_retry(self) -> None:
        sleeps: list[float] = []
        retry_events: list[int] = []
        token = CancellationToken()

        policy = RetryPolicy(max_attempts=4, base_delay=2.0)
        runner = RetryRunner(
            policy=policy,
            sleeper=sleeps.append,
            on_retry=lambda att, exc, delay: retry_events.append(att),
        )

        def task(attempt: int) -> None:
            token.cancel("user_stop")
            raise RuntimeError("interrupted")

        receipt = runner.run("job-mid", task, token=token)
        self.assertEqual(receipt.status, "cancelled")
        self.assertEqual(receipt.attempts, 1)
        self.assertEqual(receipt.cancel_reason, "user_stop")
        self.assertEqual(sleeps, [])
        self.assertEqual(retry_events, [])

        record = runner.get_record("job-mid")
        assert record is not None
        self.assertEqual(record.status, "cancelled")
        self.assertEqual(record.attempts, 1)
        self.assertEqual(record.cancel_reason, "user_stop")


if __name__ == "__main__":
    unittest.main()
