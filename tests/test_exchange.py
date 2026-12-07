"""挂失、换证等待与重启一致性。"""

from __future__ import annotations

from conftest import START


def bundle(client, print_nos=("PR-001",), seconds=120):
    resp = client.post(
        "/api/manifests", json={"print_nos": list(print_nos), "valid_seconds": seconds}
    )
    assert resp.status_code == 200
    return resp.json()


def test_loss_marks_cert_lost_and_is_idempotent(client):
    first = client.post("/api/loss-reports", json={"cert_no": "C-001-A"}).json()
    assert first["already_reported"] is False
    assert first["print_no"] == "PR-001"
    assert client.get("/api/certificates/C-001-A").json()["status"] == "lost"

    second = client.post("/api/loss-reports", json={"cert_no": "C-001-A"}).json()
    assert second["already_reported"] is True
    assert second["loss_report_id"] == first["loss_report_id"]
    assert second["reported_at"] == first["reported_at"]


def test_loss_unknown_cert(client):
    assert client.post("/api/loss-reports", json={"cert_no": "NOPE"}).status_code == 404


def test_claim_requires_loss_report(client):
    resp = client.post("/api/claims", json={"old_cert_no": "C-002-A"})
    assert resp.status_code == 409
    assert resp.json()["error"] == "loss_report_required"


def test_claim_blocked_while_manifest_still_accepts_old_cert(client, clock):
    bundle(client, seconds=180)
    client.post("/api/loss-reports", json={"cert_no": "C-001-A"})
    resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
    assert resp["already_issued"] is False
    assert resp["new_cert_no"] is None
    wait = resp["exchange_wait"]
    assert wait["wait_seconds"] == 180
    assert wait["retry_at"] == "2027-01-15T08:03:00.000Z"

    clock.advance(100)
    again = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
    assert again["exchange_wait"]["wait_seconds"] == 80


def test_claim_uses_latest_expiry_across_manifests(client, clock):
    bundle(client, ["PR-001"], seconds=60)
    clock.advance(30)
    bundle(client, ["PR-001"], seconds=120)
    client.post("/api/loss-reports", json={"cert_no": "C-001-A"})
    clock.advance(10)  # 第一篇已过 40 秒，第二篇刚开始 10 秒
    resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
    wait = resp["exchange_wait"]
    assert wait["wait_seconds"] == 110  # 到第二篇清单（最晚）到期
    assert wait["retry_at"] == "2027-01-15T08:02:30.000Z"
    assert len(wait["manifest_ids"]) == 2


def test_manifest_exported_after_loss_does_not_pin_old_cert(client, clock):
    client.post("/api/loss-reports", json={"cert_no": "C-002-A"})
    # 挂失之后导出的清单不含旧证，不应造成等待，立刻可领
    bundle(client, ["PR-002"], seconds=600)
    resp = client.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
    assert resp["new_cert_no"] is not None
    assert resp["already_issued"] is False


def test_export_and_loss_race_counts_manifest_expiry(client, clock):
    """导出与挂失同时发生：先导出后挂失，等待时间仍含这篇清单。"""
    bundle(client, ["PR-003"], seconds=300)
    client.post("/api/loss-reports", json={"cert_no": "C-003-A"})
    view = client.get("/api/certificates/C-003-A").json()
    assert view["status"] == "lost"
    # 导出时仍有效、且挂失前生成的清单，必须计入等待
    assert view["exchange_wait"]["wait_seconds"] == 300

    clock.advance(300)
    claim = client.post("/api/claims", json={"old_cert_no": "C-003-A"}).json()
    assert claim["new_cert_no"] is not None


def test_claim_immediately_when_no_manifest_pins(client):
    client.post("/api/loss-reports", json={"cert_no": "C-004-A"})
    resp = client.post("/api/claims", json={"old_cert_no": "C-004-A"}).json()
    assert resp["already_issued"] is False
    assert resp["new_cert_no"].startswith("R-PR-004-")


def test_claim_is_idempotent_and_returns_same_new_cert(client, clock):
    client.post("/api/loss-reports", json={"cert_no": "C-004-A"})
    first = client.post("/api/claims", json={"old_cert_no": "C-004-A"}).json()
    clock.advance(500)
    second = client.post("/api/claims", json={"old_cert_no": "C-004-A"}).json()
    assert second["already_issued"] is True
    assert second["new_cert_no"] == first["new_cert_no"]
    assert second["claimed_at"] == first["claimed_at"]
    assert second["exchange_wait"] is None


def test_new_cert_flows_into_manifests_and_old_cert_stops(client):
    client.post("/api/loss-reports", json={"cert_no": "C-004-A"})
    new_no = client.post("/api/claims", json={"old_cert_no": "C-004-A"}).json()["new_cert_no"]
    fresh = bundle(client, ["PR-004"])["manifests"][0]
    assert fresh["items"] == [{"print_no": "PR-004", "cert_no": new_no}]

    view = client.get("/api/certificates/C-004-A").json()
    assert view["status"] == "replaced"
    assert view["replaced_by"] == new_no
    assert view["exchange"]["new_cert_no"] == new_no

    # 换发后再挂失，仍是原有的挂失记录（幂等），不会新建第二条
    retry = client.post("/api/loss-reports", json={"cert_no": "C-004-A"}).json()
    assert retry["already_reported"] is True


def test_state_survives_restart(tmp_path, clock, new_client):
    with new_client() as first:
        first.post("/api/loss-reports", json={"cert_no": "C-002-A"})
    # 记下发证结果
    with new_client() as second:
        issued = second.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
        new_no = issued["new_cert_no"]
    with new_client(START + 3600) as third:
        again = third.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
        assert again["already_issued"] is True
        assert again["new_cert_no"] == new_no
        loss_retry = third.post("/api/loss-reports", json={"cert_no": "C-002-A"}).json()
        assert loss_retry["already_reported"] is True
        manifest = bundle(third, ["PR-002"])["manifests"][0]
        assert manifest["items"][0]["cert_no"] == new_no
        assert third.get("/api/certificates/C-002-A").json()["replaced_by"] == new_no


def test_old_manifest_remains_verifiable_after_restart(tmp_path, new_client):
    with new_client() as first:
        manifest = bundle(first, ["PR-002"], seconds=600)["manifests"][0]
    with new_client(START + 100) as second:
        # 密钥存在 SQLite 中，重启后旧清单仍能通过验签
        resp = second.post(
            "/api/verify",
            json={"manifest": manifest, "print_no": "PR-002", "cert_no": "C-002-A"},
        )
        assert resp.status_code == 200
    with new_client(START + 601) as third:
        resp = third.post(
            "/api/verify",
            json={"manifest": manifest, "print_no": "PR-002", "cert_no": "C-002-A"},
        )
        assert resp.status_code == 410
