"""清单导出与离线验号。"""

from __future__ import annotations

from conftest import START, make_client


def bundle(client, print_nos=("PR-001",), seconds=120):
    resp = client.post(
        "/api/manifests", json={"print_nos": list(print_nos), "valid_seconds": seconds}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_seeded_prints_and_certificates(client):
    data = client.get("/api/prints").json()["prints"]
    assert [p["print_no"] for p in data] == ["PR-001", "PR-002", "PR-003", "PR-004"]
    for item in data:
        assert len(item["certificates"]) == 1
        assert item["certificates"][0]["status"] == "active"


def test_batch_manifest_covers_requested_prints_only(client):
    data = bundle(client, ["PR-001", "PR-002"], seconds=300)
    assert data["valid_seconds"] == 300
    assert data["issued_at"].endswith("Z")
    assert len(data["manifests"]) == 2
    assert {m["print_no"] for m in data["manifests"]} == {"PR-001", "PR-002"}
    for m in data["manifests"]:
        assert len(m["items"]) == 1
        assert m["items"][0]["cert_no"].endswith("-A")
        assert m["signature"]


def test_manifest_seconds_are_requested_value(client):
    m = bundle(client, ["PR-001"], seconds=45)["manifests"][0]
    issued = client.get("/api/prints/PR-001/manifest?valid_seconds=45").json()
    for manifest in (m, issued):
        from datetime import datetime

        start = datetime.fromisoformat(manifest["issued_at"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(manifest["expires_at"].replace("Z", "+00:00"))
        assert (end - start).total_seconds() == 45


def test_verify_with_valid_manifest(client):
    m = bundle(client)["manifests"][0]
    resp = client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-001", "cert_no": "C-001-A"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True and body["mode"] == "offline"


def test_verify_rejects_at_zero_and_after_expiry(client, clock):
    m = bundle(client, seconds=60)["manifests"][0]
    clock.advance(59.5)
    assert client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-001", "cert_no": "C-001-A"}
    ).status_code == 200
    clock.advance(0.5)  # 恰好到期即拒绝
    resp = client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-001", "cert_no": "C-001-A"}
    )
    assert resp.status_code == 410
    assert resp.json()["error"] == "manifest_expired"


def test_verify_rejects_cert_not_on_manifest(client):
    m = bundle(client, ["PR-001"])["manifests"][0]
    assert client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-001", "cert_no": "C-002-A"}
    ).status_code == 403
    assert client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-002", "cert_no": "C-002-A"}
    ).status_code == 403


def test_tampered_manifest_rejected(client):
    m = bundle(client, seconds=60)["manifests"][0]
    m["expires_at"] = "2099-01-01T00:00:00.000Z"
    resp = client.post(
        "/api/verify", json={"manifest": m, "print_no": "PR-001", "cert_no": "C-001-A"}
    )
    assert resp.status_code == 422
    assert resp.json()["error"] == "manifest_signature_invalid"


def test_manifest_from_other_secret_rejected(client):
    m = bundle(client, seconds=60)["manifests"][0]
    forged = dict(m, signature="A" * 64)
    assert client.post(
        "/api/verify", json={"manifest": forged, "print_no": "PR-001", "cert_no": "C-001-A"}
    ).status_code == 422


def test_unknown_print_and_invalid_seconds(client):
    assert client.get("/api/prints/NOPE/manifest").status_code == 404
    assert client.get("/api/prints/PR-001/manifest?valid_seconds=0").status_code == 422
    assert client.get("/api/prints/PR-001/manifest?valid_seconds=-1").status_code == 422


def test_unauthorized_after_loss_new_manifest_drops_old_cert(client):
    assert client.post("/api/loss-reports", json={"cert_no": "C-002-A"}).status_code == 200
    fresh = bundle(client, ["PR-002"])["manifests"][0]
    assert fresh["items"] == []
    # 旧证的清单仍按签发时的内容验，但新清单不认旧证
    resp = client.post(
        "/api/verify", json={"manifest": fresh, "print_no": "PR-002", "cert_no": "C-002-A"}
    )
    assert resp.status_code == 403


def test_signing_key_is_public_and_matches_manifest(client):
    key = client.get("/api/signing-key").json()
    manifest = bundle(client)["manifests"][0]
    assert key["algorithm"] == "Ed25519"
    assert key["public_key"] == manifest["signer_public_key"]


def test_offline_booth_can_verify_without_server(tmp_path):
    """展位只用本地清单 + 公钥 + 本地时间即可验号，无需访问服务。"""
    from app.clock import FakeClock
    from app.manifest import iso_to_epoch, verify_signature
    from app.models import SignedManifest

    with make_client(tmp_path / "booth.db", FakeClock(START)) as c:
        manifest = bundle(c, seconds=120)["manifests"][0]
        public_key = c.get("/api/signing-key").json()["public_key"]

    m = SignedManifest(**manifest)
    assert verify_signature(public_key, m)
    now = iso_to_epoch(m.issued_at) + 30
    assert now < iso_to_epoch(m.expires_at)  # 本地判断未到期
    assert any(i.cert_no == "C-001-A" for i in m.items)


def test_batch_with_unknown_print_writes_nothing(client):
    resp = client.post(
        "/api/manifests", json={"print_nos": ["PR-001", "NOPE"], "valid_seconds": 60}
    )
    assert resp.status_code == 404
    # 整批回滚：没有留下 PR-001 的半批清单，随后的领取不等任何清单
    assert client.post(
        "/api/loss-reports", json={"cert_no": "C-001-A"}
    ).status_code == 200
    claim = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
    assert claim["new_cert_no"] is not None
