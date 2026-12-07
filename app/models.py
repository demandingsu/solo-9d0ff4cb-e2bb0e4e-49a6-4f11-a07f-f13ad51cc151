"""API 请求与响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_VALID_SECONDS = 7 * 24 * 3600


class ManifestRequest(BaseModel):
    """展位按画号批量取清单，并指定清单有效秒数。"""

    print_nos: list[str] = Field(
        ..., min_length=1, max_length=100, examples=[["PR-001", "PR-002"]]
    )
    valid_seconds: int = Field(
        120,
        ge=1,
        le=MAX_VALID_SECONDS,
        description="清单有效秒数，允许 1 秒到 7 天。",
        examples=[600],
    )

    @field_validator("print_nos")
    @classmethod
    def _dedupe(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for item in value:
            if item not in seen:
                seen.append(item)
        return seen


class ManifestItem(BaseModel):
    print_no: str
    cert_no: str


class SignedManifest(BaseModel):
    """展位离线保存的清单；signature 防止条目和有效期被篡改。"""

    manifest_id: str
    version: int = 1
    print_no: str
    booth_id: str
    issued_at: str
    expires_at: str
    valid_seconds: int
    items: list[ManifestItem]
    signature: str
    signer_public_key: str


class ManifestBundle(BaseModel):
    """一次批量取回的一组清单。"""

    bundle_id: str
    booth_id: str
    valid_seconds: int
    issued_at: str
    expires_at: str
    manifests: list[SignedManifest]


class VerifyRequest(BaseModel):
    manifest: SignedManifest
    print_no: str = Field(..., examples=["PR-001"])
    cert_no: str = Field(..., examples=["C-001-A"])


class VerifyResponse(BaseModel):
    valid: bool
    mode: Literal["offline"]
    manifest_id: str
    print_no: str
    cert_no: str
    expires_at: str
    checked_at: str


class LossReportRequest(BaseModel):
    cert_no: str = Field(..., examples=["C-001-A"])


class LossReportSummary(BaseModel):
    loss_report_id: int
    print_no: str
    reported_at: str


class LossReportResponse(BaseModel):
    loss_report_id: int
    cert_no: str
    print_no: str
    reported_at: str
    already_reported: bool


class ExchangeSummary(BaseModel):
    new_cert_no: str
    claimed_at: str


class ExchangeWaitInfo(BaseModel):
    retry_at: str
    wait_seconds: int
    manifest_ids: list[str]


class ClaimRequest(BaseModel):
    old_cert_no: str = Field(..., examples=["C-001-A"])


class ClaimResponse(BaseModel):
    old_cert_no: str
    already_issued: bool
    # 有清单仍认旧证时暂不发证，只返回最晚到期时间；此时下面两个字段为空。
    new_cert_no: str | None = None
    claimed_at: str | None = None
    exchange_wait: ExchangeWaitInfo | None = None


class CertificateView(BaseModel):
    cert_no: str
    print_no: str
    status: Literal["active", "lost", "replaced"]
    issued_at: str
    replaced_by: str | None = None
    loss_report: LossReportSummary | None = None
    exchange: ExchangeSummary | None = None
    exchange_wait: ExchangeWaitInfo | None = None


class CertificateEntry(BaseModel):
    cert_no: str
    status: Literal["active", "lost", "replaced"]


class PrintEntry(BaseModel):
    print_no: str
    title: str
    artist: str
    certificates: list[CertificateEntry]


class PrintListResponse(BaseModel):
    prints: list[PrintEntry]



class ClockState(BaseModel):
    epoch: float


class ClockAdvanceRequest(BaseModel):
    seconds: float = Field(ge=0, le=7 * 24 * 3600, examples=[120])


class BackfillStatus(BaseModel):
    """旧清单条目索引的整理进度。"""

    running: bool
    total_manifests: int
    indexed_manifests: int
    pending_manifests: int


class BackfillBatchRequest(BaseModel):
    # 0 或省略表示一直整理到完；正数表示最多整理多少批（每批最多 100 张清单）。
    max_batches: int = Field(0, ge=0, examples=[1])
