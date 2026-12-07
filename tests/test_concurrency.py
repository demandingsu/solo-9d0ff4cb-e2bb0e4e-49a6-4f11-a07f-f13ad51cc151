"""并发：同一画作的清单导出与挂失互斥，挂失后导出的清单绝不含旧证。"""

from __future__ import annotations

import threading

from app.clock import FakeClock
from app.manifest import iso_to_epoch
from conftest import make_client


def test_concurrent_export_and_loss_never_leaks_lost_cert(tmp_path):
    clock = FakeClock()
    client = make_client(tmp_path / "race.db", clock)
    exported: list[tuple[float, dict]] = []
    lock = threading.Lock()

    def exporter():
        for _ in range(40):
            manifest = client.post(
                "/api/manifests", json={"print_nos": ["PR-001"], "valid_seconds": 30}
            ).json()["manifests"][0]
            with lock:
                exported.append((iso_to_epoch(manifest["issued_at"]), manifest))

    def loser():
        client.post("/api/loss-reports", json={"cert_no": "C-001-A"})

    threads = [threading.Thread(target=exporter), threading.Thread(target=loser)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    reported = iso_to_epoch(
        client.get("/api/certificates/C-001-A").json()["loss_report"]["reported_at"]
    )
    bad = [
        m for issued, m in exported
        if issued > reported
        and any(i["cert_no"] == "C-001-A" for i in m["items"])
    ]
    assert bad == []
