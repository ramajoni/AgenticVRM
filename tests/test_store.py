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
