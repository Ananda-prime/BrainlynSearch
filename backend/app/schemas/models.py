"""Pydantic request/response schemas for all API domains."""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field

# Authentication Schemas
class UserSignup(BaseModel):
    name: str
    email: str
    password: str
    phone: Optional[str] = None
    signup_type: str = "law_professional"  # "law_professional", "org_create", "org_join"
    org_name: Optional[str] = None

class VerifyOtpRequest(BaseModel):
    email: str
    otp: str

class ResendOtpRequest(BaseModel):
    email: str

class UpdateRoleRequest(BaseModel):
    role: str
    organization_name: Optional[str] = None
    organization_domain: Optional[str] = None
    tenant_id: Optional[str] = None
    subscription_status: Optional[str] = None

class UpdateStatusRequest(BaseModel):
    is_approved: bool

class UpdateSubscriptionRequest(BaseModel):
    subscription_status: str  # "purchased", "unpurchased", "subscribed", "unsubscribed"

class CreateUserRequest(BaseModel):
    email: str
    password: Optional[str] = None
    full_name: Optional[str] = None
    role: str = "law_professional"
    organization_name: Optional[str] = None
    organization_domain: Optional[str] = None
    tenant_id: Optional[str] = None
    subscription_status: Optional[str] = "unpurchased"

class CreateOrgRequest(BaseModel):
    organization_name: str
    organization_domain: Optional[str] = None
    admin_email: Optional[str] = None
    admin_name: Optional[str] = None
    admin_password: Optional[str] = None

class SearchRequest(BaseModel):
    name: Optional[str] = ""
    state: Optional[str] = None
    district: Optional[str] = None
    registration_date: Optional[str] = None
    cnr: Optional[str] = None
    court_type: Optional[str] = "all"
    page: int = Field(default=1, ge=1, le=500)
    size: Optional[int] = Field(default=20, ge=1, le=100)
    petitioner: Optional[bool] = False
    respondent: Optional[bool] = False
    threshold: Optional[float] = None
    # Optional neutral candidate disambiguation clues (processed silently in background)
    father_name: Optional[str] = None
    age: Optional[int] = None
    dob: Optional[str] = None
    location_hint: Optional[str] = None

class SuggestRequest(BaseModel):
    name: str
    field: Optional[str] = "party_name"

class AMLScreenRequest(BaseModel):
    name: str
    dob: Optional[str] = None
    country: Optional[str] = "in"
    identifier: Optional[str] = None
    min_score: Optional[float] = 0.72
    size: Optional[int] = Field(default=25, ge=1, le=100)

class MCAScreenRequest(BaseModel):
    name: str
    din: Optional[str] = None
    cin: Optional[str] = None
    min_score: Optional[float] = 0.78
    size: Optional[int] = Field(default=25, ge=1, le=100)

class DefaulterTribunalScreenRequest(BaseModel):
    name: str
    pan: Optional[str] = None
    din: Optional[str] = None
    cin: Optional[str] = None
    threshold: Optional[float] = 0.72
    limit: Optional[int] = Field(default=30, ge=1, le=100)

class PublicPreviewRequest(BaseModel):
    search_type: str = "party"  # "party" | "case" | "cnr" | "company"
    query: str = ""
    party_type: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    court_type: Optional[str] = "all"
    case_category: Optional[str] = None
    year_filing: Optional[str] = None
    case_type: Optional[str] = None
    court_name: Optional[str] = None
    cin: Optional[str] = None
    scope: Optional[str] = None

class PayPerSearchSendOtpRequest(BaseModel):
    email: str
    phone: str


class PayPerSearchVerifyOtpRequest(BaseModel):
    email: str
    phone: str
    otp: str

class CreatePaymentOrderRequest(BaseModel):
    preview_token: str
    email: Optional[str] = ""
    phone: Optional[str] = ""
    disclaimer_accepted: bool = False


class VerifyPaymentRequest(BaseModel):
    preview_token: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str

class SupportInquiryRequest(BaseModel):
    name: str
    email: str
    phone: Optional[str] = None
    topic: Optional[str] = "general"  # "enterprise" | "support" | "billing" | "general"
    message: str

class CreatePlanOrderRequest(BaseModel):
    plan: str  # "professional" | "enterprise"


class VerifyPlanPaymentRequest(BaseModel):
    plan: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str

class PartnerSearchRequest(BaseModel):
    name: Optional[str] = None
    cnr: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    court_type: Optional[str] = "all"
    registration_date: Optional[str] = None
    threshold: Optional[float] = 0.75
    petitioner: Optional[bool] = False
    respondent: Optional[bool] = False
    page: int = Field(default=1, ge=1, le=500)
    page_size: int = Field(default=20, ge=1, le=100)

class PartnerReportRequest(BaseModel):
    name: str
    cnr: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    court_type: Optional[str] = "all"
    registration_date: Optional[str] = None
    pan: Optional[str] = None
    cin: Optional[str] = None
    din: Optional[str] = None
    threshold: Optional[float] = 0.75
    max_records: int = 50
    pdf_password: Optional[str] = None

class CreateApiKeyRequest(BaseModel):
    key_name: str
    organization_name: Optional[str] = None
    rate_limit_per_min: Optional[int] = 60

class ScreenerRequest(BaseModel):
    court_type: str = "all"
    threshold: float = 0.90

class ReportRequest(BaseModel):
    query_name:      str
    pan:             Optional[str] = ""
    address:         Optional[str] = ""
    region:          Optional[str] = ""
    matches:         List[dict]    = []
    aml_count:       Optional[int] = 0
    mca_count:       Optional[int] = 0
    defaulter_count: Optional[int] = 0
    tribunal_count:  Optional[int] = 0


class CompleteReportRequest(BaseModel):
    results: List[ReportRequest]

class LogEventRequest(BaseModel):
    report_name: Optional[str] = None
    search_query: Optional[str] = None
    details: Optional[str] = None
    risk_level: Optional[str] = "low"
    search_id: Optional[str] = None
    report_id: Optional[str] = None
