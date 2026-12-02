"""The store's one SQLite connection is shared by the event loop and FastAPI's worker threads - no network."""
import threading
from datetime import datetime, timezone

from vrm.core.store import Store


def test_the_store_can_be_used_from_several_threads_at_once(tmp_path):
    # The live console polls (worker threads) while background loops write (event loop): before the connection
    # was locked, this raised "sqlite3.InterfaceError: bad parameter or other API misuse".
    store = Store(tmp_path / "vrm.db")
    now = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
    for i in range(4):
        store.create_case(f"wc:case{i}", "wc", f"Customer {i}", now)
    errors = []

    def work(i: int) -> None:
        cid = f"wc:case{i % 4}"
        try:
            for n in range(150):
                store.log(cid, "system", "test", f"event {n}", now)
                store.update_case(cid, stage="collecting" if n % 2 else "new")
                assert store.get_case(cid).customer_id == cid
                store.timeline(cid)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(len(store.timeline(f"wc:case{i}")) for i in range(4)) == 8 * 150


def test_a_pending_call_is_claimed_by_one_caller_only_even_at_the_same_moment(tmp_path):
    # Two incoming calls with the same token: only one may be answered with the customer's details.
    store = Store(tmp_path / "vrm.db")
    now = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    store.create_case("wc:c1", "wc", "Customer", now)
    store.update_case("wc:c1", voice_attempt_id="openai:nonce-1")
    start, results = threading.Barrier(8), []

    def claim():
        start.wait()
        results.append(store.claim_voice_attempt("wc:c1", "openai:nonce-1"))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and store.get_case("wc:c1").voice_attempt_id is None
    assert store.claim_voice_attempt("wc:c1", "openai:other") is False
