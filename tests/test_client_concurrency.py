"""One client shared by many threads."""

import threading
import unittest
from typing import Any

from fake_lexq import FakeLexq, client_for, echo


class ConcurrencyTest(unittest.TestCase):
    def test_one_client_serves_many_threads_at_once(self) -> None:
        threads, calls = 16, 25
        results: list[Any] = []
        lock = threading.Lock()
        # Without retries, so that an attempt that fails only under load is not hidden.
        with FakeLexq(echo()) as fake:
            client = client_for(fake, retries=False)

            def work(worker: int) -> None:
                for number in range(calls):
                    result = client.execute("g", {"worker": worker, "number": number}, fallback=lambda e: e)
                    with lock:
                        results.append((worker, number, result))

            pool = [threading.Thread(target=work, args=(worker,)) for worker in range(threads)]
            for thread in pool:
                thread.start()
            for thread in pool:
                thread.join()
        self.assertEqual(len(results), threads * calls)
        for worker, number, result in results:
            self.assertEqual(result.source, "lexq")
            # Each call got the decision for its own facts.
            self.assertEqual((result.input_facts["worker"], result.input_facts["number"]), (worker, number))
        self.assertEqual(len({r.headers["idempotency-key"] for r in fake.received}), threads * calls)


if __name__ == "__main__":
    unittest.main()
