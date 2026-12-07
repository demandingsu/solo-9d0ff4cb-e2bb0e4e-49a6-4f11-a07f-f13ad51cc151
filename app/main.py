"""服务入口：清单导出、离线验号、挂失与换证。"""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI, Query, Request

from .admin import router as admin_router
from .backfill import BackfillRunner
from .business import ExchangeService
from .clock import DemoClock, SystemClock
from .errors import install_error_handlers
from .models import (
    CertificateView,
    ClaimRequest,
    ClaimResponse,
    LossReportRequest,
    LossReportResponse,
    ManifestBundle,
    ManifestRequest,
    PrintListResponse,
    SignedManifest,
    VerifyRequest,
    VerifyResponse,
)
from .seed import CERTIFICATES, PRINTS
from .store import Store

DEFAULT_DB = os.environ.get("EXCHANGE_DB", "/data/exchange.db")


def create_app(
    db_path: str | None = None,
    clock=None,
    demo_clock: bool | None = None,
    private_key_hex: str | None = None,
    public_key_hex: str | None = None,
    auto_backfill: bool | None = None,
) -> FastAPI:
    if demo_clock is None:
        demo_clock = os.environ.get("EXCHANGE_DEMO_CLOCK", "0") == "1"
    if auto_backfill is None:
        auto_backfill = os.environ.get("EXCHANGE_AUTO_BACKFILL", "1") == "1"
    if clock is None:
        clock = DemoClock() if demo_clock else SystemClock()
    store = Store(db_path or DEFAULT_DB)
    env_private = private_key_hex or os.environ.get("MANIFEST_PRIVATE_KEY", "").strip()
    env_public = public_key_hex or os.environ.get("MANIFEST_PUBLIC_KEY", "").strip()
    env_private = env_private or None
    env_public = env_public or None
    if env_private and not env_public:
        env_public = (
            Ed25519PrivateKey.from_private_bytes(bytes.fromhex(env_private))
            .public_key()
            .public_bytes(Encoding.Raw, PublicFormat.Raw)
            .hex()
        )
    private_key_hex, public_key_hex = store.initialize(
        PRINTS, CERTIFICATES, clock.now_epoch(), env_private, env_public
    )
    service = ExchangeService(store, clock, private_key_hex, public_key_hex)
    # 旧数据卷升级后的后台整理：分批回填条目索引，中断重启自动续跑。
    backfill_runner = BackfillRunner(store)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if auto_backfill:
            backfill_runner.start()
        try:
            yield
        finally:
            backfill_runner.stop()

    app = FastAPI(
        title="版画收藏证换证服务",
        description=(
            "展位在断网前按画号批量下载带签名的验号清单，凭清单、画号与证号离线核验收藏证。\n\n"
            "换证流程：下载清单 → 挂失旧证 → 领取新证。\n"
            "挂失后若有清单仍认旧证（清单尚未到期且条目含旧证号），暂不发新证，"
            "返回这些清单的最晚到期时间；等待时间同时计入导出时仍有效的清单。\n"
            "柜台按旧证号直接查条目索引定位等待清单，空清单自动跳过；"
            "旧数据卷由后台分批整理，整理期间查证、领证不受影响。\n"
            "所有状态存于 SQLite，进程重启后不变。"
        ),
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.service = service
    app.state.clock = clock
    app.state.public_key = public_key_hex
    app.state.backfill_runner = backfill_runner
    # 演示时钟只在显式开启时可用；生产环境为 None，管理接口返回 404。
    app.state.demo_clock = clock if demo_clock and isinstance(clock, DemoClock) else None
    install_error_handlers(app)
    app.include_router(admin_router)

    def svc(request: Request) -> ExchangeService:
        return request.app.state.service

    @app.get("/healthz", tags=["运维"])
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/api/signing-key", tags=["清单"], summary="展位离线验号所需的签名公钥")
    def signing_key(request: Request):
        return {"algorithm": "Ed25519", "public_key": request.app.state.public_key}

    @app.get("/api/prints", response_model=PrintListResponse, tags=["画作"])
    def list_prints(request: Request):
        return {"prints": svc(request).list_prints()}

    @app.get(
        "/api/prints/{print_no}/manifest",
        response_model=SignedManifest,
        tags=["清单"],
        summary="按画号取清单（指定有效秒数）",
    )
    def get_manifest(
        print_no: str,
        valid_seconds: int = Query(120, ge=1, le=7 * 24 * 3600),
        request: Request = None,
    ):
        return svc(request).issue_manifest(print_no, valid_seconds)

    @app.post(
        "/api/manifests",
        response_model=ManifestBundle,
        tags=["清单"],
        summary="按画号批量取清单（指定有效秒数），清单立即生效",
    )
    def post_manifests(body: ManifestRequest, request: Request):
        bundle_id = f"B-{uuid.uuid4().hex}"
        manifests = svc(request).issue_manifests(body.print_nos, body.valid_seconds)
        return ManifestBundle(
            bundle_id=bundle_id,
            booth_id=svc(request).booth_id,
            valid_seconds=body.valid_seconds,
            issued_at=manifests[0].issued_at,
            expires_at=manifests[0].expires_at,
            manifests=manifests,
        )

    @app.post(
        "/api/verify",
        response_model=VerifyResponse,
        tags=["清单"],
        summary="凭清单、画号、证号离线验号；到期即拒绝",
    )
    def verify(body: VerifyRequest, request: Request):
        return svc(request).verify(body.manifest, body.print_no, body.cert_no)

    @app.get(
        "/api/certificates/{cert_no}",
        response_model=CertificateView,
        tags=["挂失与换证"],
        summary="查看证状态与换证等待信息",
    )
    def certificate(cert_no: str, request: Request):
        return svc(request).certificate_view(cert_no)

    @app.post(
        "/api/loss-reports",
        response_model=LossReportResponse,
        tags=["挂失与换证"],
        summary="按旧证号挂失（重试沿用原记录）",
    )
    def report_loss(body: LossReportRequest, request: Request):
        return svc(request).report_loss(body.cert_no)

    @app.post(
        "/api/claims",
        response_model=ClaimResponse,
        tags=["挂失与换证"],
        summary="领取新证；有清单仍认旧证时返回最晚到期时间",
    )
    def claim(body: ClaimRequest, request: Request):
        return svc(request).claim(body.old_cert_no)

    return app
