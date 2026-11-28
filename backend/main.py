"""
BodaCredit — FastAPI Backend
Run with: uvicorn main:app --reload --port 8000
"""

import logging
import os
import uuid
import warnings
from datetime import datetime, timedelta
from typing import Optional

import bcrypt
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import Application, Rider, SessionLocal

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bodacredit")

warnings.filterwarnings("ignore")

from pipeline.scoring import (
    calculate_loan_recommendation,
    derive_features,
    load_models,
    prepare_features,
    run_ml_scoring,
    validate_rider_data,
)
from pipeline.fairness import run_fairness_checks
from pipeline.mpesa_parser import parse_statement


# ─────────────────────────────────────────────
# ENVIRONMENT CONFIG
# ─────────────────────────────────────────────
# In production these come from Render environment variables.
# Locally they fall back to safe defaults for development.

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 8   # 8-hour sessions — one working day

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")
IS_PROD = os.getenv("ENV", "dev") == "prod"

# IS_PROD must be defined before this check
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    if IS_PROD:
        raise RuntimeError("SECRET_KEY must be set in production")
    SECRET_KEY = "dev-only-secret"

COOKIE_NAME = "bodacredit_token"
COOKIE_SAMESITE = "none" if IS_PROD else "lax"


# ─────────────────────────────────────────────
# APP SETUP
# ─────────────────────────────────────────────

app = FastAPI(
    title="BodaCredit Scoring API",
    description="Credit scoring for Nairobi boda-boda riders",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://creditscorebodaboda.vercel.app", "http://localhost:5173"],
    allow_credentials=True,  # MUST be True for cookies
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────
# AUTH SETUP
# ─────────────────────────────────────────────
# The officer account is read from environment variables
# (ADMIN_USERNAME, ADMIN_FULL_NAME, ADMIN_SACCO_ID, ADMIN_HASHED_PASSWORD).
# sacco_id scopes what data the officer can see.
# TODO: move users to a database table to support multiple officers.

_admin_username = os.getenv("ADMIN_USERNAME", "admin")
USERS_DB = {
    _admin_username: {
        "username":        _admin_username,
        "full_name":       os.getenv("ADMIN_FULL_NAME", ""),
        "sacco_id":        os.getenv("ADMIN_SACCO_ID", ""),
        "hashed_password": os.getenv("ADMIN_HASHED_PASSWORD", ""),
        "disabled":        False,
    },
}


# ─────────────────────────────────────────────
# AUTH HELPERS
# ─────────────────────────────────────────────

def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


def get_user(username: str) -> Optional[dict]:
    return USERS_DB.get(username)


def authenticate_user(username: str, password: str) -> Optional[dict]:
    user = get_user(username)
    if not user:
        return None
    if not user["hashed_password"]:
        return None
    if not verify_password(password, user["hashed_password"]):
        return None
    if user.get("disabled"):
        return None
    return user


def create_access_token(data: dict) -> str:
    payload = data.copy()
    payload["exp"] = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


async def get_current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE_NAME)

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired session. Please log in again.",
    )

    if not token:
        raise credentials_exception

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if not username:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = get_user(username)
    if not user or user.get("disabled"):
        raise credentials_exception
    return user


# ─────────────────────────────────────────────
# LOAD MODELS
# ─────────────────────────────────────────────

print("Loading BodaCredit models...")
xgb_model, lgb_model, model_config = load_models("models")

FEATURE_COLS = model_config["feature_cols"]
THRESHOLD    = model_config["threshold"]
XGB_WEIGHT   = model_config["xgb_weight"]
LGB_WEIGHT   = model_config["lgb_weight"]

print(f"✅ Models loaded — {len(FEATURE_COLS)} features")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ─────────────────────────────────────────────
# SCHEMAS
# ─────────────────────────────────────────────

class ApplicationRequest(BaseModel):
    rider_id:                str
    rider_name:              str = Field(min_length=2, max_length=60, pattern=r"^[^\d]+$")
    national_id:             str = Field(pattern=r"^\d{7,8}$")
    requested_amount:        float = Field(ge=1000, le=100000)
    requested_term_days:     int = Field(ge=30, le=180)
    application_month:       Optional[int] = None
    avg_daily_income:        float = Field(gt=0, le=10000)
    rider_segment:           str
    bike_ownership:          str
    loan_purpose:            str
    has_app:                 Optional[int] = 0
    is_sacco_member:         int
    sacco_tenure_months:     int = Field(ge=0, le=600)
    sacco_contribution_rate: float = Field(ge=0, le=1)
    total_loans_taken:       int = Field(ge=0, le=50)
    on_time_repayment_rate:  float = Field(ge=0, le=1)
    ever_defaulted:          int = Field(ge=0, le=1)
    active_digital_loans:    int = Field(ge=0, le=10)
    first_time_borrower:     int


class StatementRequest(BaseModel):
    raw_text: str


class SaveApplicationRequest(BaseModel):
    # Required
    national_id: str = Field(pattern=r"^\d{7,8}$")
    rider_name:  str = Field(min_length=2, max_length=60)

    # Rider profile
    phone_number:            Optional[str] = Field(default=None, max_length=20)
    rider_segment:           Optional[str] = None
    bike_ownership:          Optional[str] = None
    is_sacco_member:         int = Field(default=0, ge=0, le=1)
    sacco_tenure_months:     int = Field(default=0, ge=0, le=600)
    sacco_contribution_rate: float = Field(default=0, ge=0, le=1)
    total_loans_taken:       int = Field(default=0, ge=0, le=50)
    on_time_repayment_rate:  float = Field(default=0.75, ge=0, le=1)
    ever_defaulted:          int = Field(default=0, ge=0, le=1)
    active_digital_loans:    int = Field(default=0, ge=0, le=10)

    # Application
    requested_amount:    Optional[float] = Field(default=None, ge=0)
    requested_term_days: Optional[int] = Field(default=None, ge=0)
    avg_daily_income:    Optional[float] = Field(default=None, ge=0)
    decision:            Optional[str] = None

    # Scoring output (nested dicts from /score)
    scoring:        dict = Field(default_factory=dict)
    recommendation: dict = Field(default_factory=dict)

    # Keep extra fields (fairness, validation, etc.) for the audit log
    model_config = {"extra": "allow"}


class OverrideRequest(BaseModel):
    officer_decision: Optional[str] = None   # "APPROVED", "DECLINED" or null to revert


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def build_raw_features(application: ApplicationRequest):
    return {
        "avg_daily_income":        application.avg_daily_income,
        "rider_segment":           application.rider_segment,
        "bike_ownership":          application.bike_ownership,
        "loan_purpose":            application.loan_purpose,
        "is_sacco_member":         application.is_sacco_member,
        "sacco_tenure_months":     application.sacco_tenure_months,
        "sacco_contribution_rate": application.sacco_contribution_rate,
        "total_loans_taken":       application.total_loans_taken,
        "on_time_repayment_rate":  application.on_time_repayment_rate,
        "ever_defaulted":          application.ever_defaulted,
        "active_digital_loans":    application.active_digital_loans,
        "first_time_borrower":     application.first_time_borrower,
        "bike_owned": 1 if application.bike_ownership == "Owned" else 0,
        "has_app":    1 if application.rider_segment in ("App Rider", "Hybrid Rider") else 0,
    }


def run_full_pipeline(application: ApplicationRequest):
    raw_features = build_raw_features(application)

    rider_features = derive_features(
        raw_features,
        application.requested_amount,
        application.requested_term_days,
    )

    validation = validate_rider_data(rider_features)

    if not validation["is_valid"]:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Validation failed",
                "errors":  validation["errors"],
            },
        )

    feature_array = prepare_features(rider_features, FEATURE_COLS)

    scoring = run_ml_scoring(
        feature_array,
        xgb_model,
        lgb_model,
        XGB_WEIGHT,
        LGB_WEIGHT,
        THRESHOLD,
    )

    fairness = run_fairness_checks(
        rider_features,
        scoring,
        application.requested_amount,
        application.application_month,
    )

    recommendation = calculate_loan_recommendation(
        rider_features,
        scoring,
        application.requested_amount,
        application.requested_term_days,
    )

    return {
        "rider_id":       application.rider_id,
        "rider_name":     application.rider_name,
        "valid":          True,
        "decision":       recommendation["decision"],
        "scoring":        scoring,
        "recommendation": recommendation,
        "fairness":       fairness,
        "validation":     validation,
    }


# ─────────────────────────────────────────────
# PUBLIC ENDPOINTS (no auth required)
# ─────────────────────────────────────────────

@app.get("/")
def root():
    return {
        "status":  "running",
        "service": "BodaCredit Scoring API",
        "version": "1.0.0",
    }


@app.get("/health")
def health():
    """Public health check — used by frontend API status banner."""
    return {
        "status":        "healthy",
        "models_loaded": True,
        "features":      len(FEATURE_COLS),
        "threshold":     THRESHOLD,
    }


@app.post("/auth/login")
def login(response: Response, form_data: OAuth2PasswordRequestForm = Depends()):
    user = authenticate_user(form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = create_access_token(data={
        "sub":      user["username"],
        "sacco_id": user["sacco_id"],
    })

    # Token goes in an httpOnly cookie, not in the response body
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,             # JS cannot read this
        secure=IS_PROD,            # HTTPS only in production
        samesite=COOKIE_SAMESITE,
        max_age=60 * 60 * 8,       # 8 hours
    )

    return {
        "officer_name": user["full_name"],
        "sacco_id":     user["sacco_id"],
    }


@app.post("/auth/logout")
def logout(response: Response):
    # Attributes must match the ones used in set_cookie, or the browser
    # may not delete the cookie in production (cross-site cookies).
    response.delete_cookie(
        key=COOKIE_NAME,
        httponly=True,
        secure=IS_PROD,
        samesite=COOKIE_SAMESITE,
    )
    return {"message": "Logged out"}


# ─────────────────────────────────────────────
# PROTECTED ENDPOINTS (auth required)
# ─────────────────────────────────────────────

@app.get("/model-info")
def model_info(current_user: dict = Depends(get_current_user)):
    """Model metadata — officers only."""
    return {
        "features":    len(FEATURE_COLS),
        "threshold":   THRESHOLD,
        "xgb_weight":  XGB_WEIGHT,
        "lgb_weight":  LGB_WEIGHT,
        "performance": model_config.get("performance", {}),
    }


@app.post("/score")
def score_application(
    application: ApplicationRequest,
    current_user: dict = Depends(get_current_user),
):
    """Score a loan application.
    Requires a valid login cookie — unauthenticated requests return 401.
    """
    try:
        result = run_full_pipeline(application)
        # Attach the scoring officer's SACCO so records are scoped correctly
        result["scored_by"] = current_user["username"]
        result["sacco_id"] = current_user["sacco_id"]
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("Scoring pipeline failed")
        raise HTTPException(
            status_code=500,
            detail="Internal scoring error. Please try again.",
        )


@app.post("/parse-statement")
def parse_mpesa_statement(
    payload: StatementRequest,
    current_user: dict = Depends(get_current_user),
):
    """Parse a pasted M-Pesa statement into income/expense summary. Officers only."""
    try:
        return parse_statement(payload.raw_text)
    except Exception:
        logger.exception("Statement parsing failed")
        raise HTTPException(
            status_code=500,
            detail="Could not parse the statement. Please check the pasted text and try again.",
        )


@app.post("/validate")
def validate_only(
    application: ApplicationRequest,
    current_user: dict = Depends(get_current_user),
):
    """Validate inputs without scoring — officers only."""
    try:
        raw_features = build_raw_features(application)

        rider_features = derive_features(
            raw_features,
            application.requested_amount,
            application.requested_term_days,
        )

        validation = validate_rider_data(rider_features)

        return {
            "rider_id": application.rider_id,
            "is_valid": validation["is_valid"],
            "errors":   validation["errors"],
            "warnings": validation["warnings"],
        }

    except Exception:
        logger.exception("Validation failed")
        raise HTTPException(
            status_code=500,
            detail="Internal validation error. Please try again.",
        )


@app.post("/applications")
def save_application(
    payload: SaveApplicationRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Save a scored application and upsert the rider profile."""
    nid = payload.national_id

    rider = db.get(Rider, nid)
    if not rider:
        rider = Rider(national_id=nid, full_name=payload.rider_name)
        db.add(rider)
    rider.full_name               = payload.rider_name
    rider.phone_number            = payload.phone_number
    rider.rider_segment           = payload.rider_segment
    rider.bike_ownership          = payload.bike_ownership
    rider.is_sacco_member         = payload.is_sacco_member
    rider.sacco_tenure_months     = payload.sacco_tenure_months
    rider.sacco_contribution_rate = payload.sacco_contribution_rate
    rider.total_loans_taken       = payload.total_loans_taken
    rider.on_time_repayment_rate  = payload.on_time_repayment_rate
    rider.ever_defaulted          = payload.ever_defaulted
    rider.active_digital_loans    = payload.active_digital_loans

    db.flush()

    rec = payload.recommendation
    scoring = payload.scoring

    app_row = Application(
        id=f"APP-{uuid.uuid4().hex[:12].upper()}",
        national_id=nid,
        sacco_id=current_user["sacco_id"],
        scored_by=current_user["username"],
        rider_name=payload.rider_name,
        rider_segment=payload.rider_segment,
        requested_amount=payload.requested_amount,
        requested_term_days=payload.requested_term_days,
        avg_daily_income=payload.avg_daily_income,
        decision=payload.decision,
        pd_score=scoring.get("pd_score"),
        recommended_amount=rec.get("recommended_amount"),
        recommended_term_days=rec.get("recommended_term_days"),
        daily_repayment=rec.get("daily_repayment"),
        result_json=payload.model_dump(),
    )
    db.add(app_row)
    db.commit()
    return {"id": app_row.id}


@app.get("/applications")
def list_applications(
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    rows = (
        db.query(Application)
        .filter(Application.sacco_id == current_user["sacco_id"])
        .order_by(Application.submitted_at.desc())
        .all()
    )
    return [
        {
            **(r.result_json or {}),
            "id": r.id,
            "national_id": r.national_id,
            "submitted_at": r.submitted_at.isoformat() + "Z",
            "officer_decision": r.officer_decision,
            "officer_decided_by": r.officer_decided_by,
        }
        for r in rows
    ]


@app.patch("/applications/{app_id}")
def override_application(
    app_id: str,
    body: OverrideRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    row = db.get(Application, app_id)
    if not row or row.sacco_id != current_user["sacco_id"]:
        raise HTTPException(status_code=404, detail="Application not found")
    if body.officer_decision not in (None, "APPROVED", "DECLINED"):
        raise HTTPException(status_code=422, detail="Invalid decision")
    row.officer_decision   = body.officer_decision
    row.officer_decided_by = current_user["username"] if body.officer_decision else None
    row.officer_decided_at = datetime.utcnow() if body.officer_decision else None
    db.commit()
    return {"id": row.id, "officer_decision": row.officer_decision}


@app.get("/riders/{national_id}")
def get_rider(
    national_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    rider = db.get(Rider, national_id.strip())
    if not rider:
        raise HTTPException(status_code=404, detail="Rider not found")
    count = db.query(Application).filter(Application.national_id == rider.national_id).count()
    return {
        "national_id": rider.national_id,
        "full_name": rider.full_name,
        "phone_number": rider.phone_number,
        "rider_segment": rider.rider_segment,
        "bike_ownership": rider.bike_ownership,
        "is_sacco_member": rider.is_sacco_member,
        "sacco_tenure_months": rider.sacco_tenure_months,
        "sacco_contribution_rate": rider.sacco_contribution_rate,
        "total_loans_taken": rider.total_loans_taken,
        "on_time_repayment_rate": rider.on_time_repayment_rate,
        "ever_defaulted": rider.ever_defaulted,
        "active_digital_loans": rider.active_digital_loans,
        "loan_count": count,
    }


@app.get("/me")
def get_me(current_user: dict = Depends(get_current_user)):
    """Returns the logged-in officer's profile. Used by the frontend on load."""
    return {
        "username":  current_user["username"],
        "full_name": current_user["full_name"],
        "sacco_id":  current_user["sacco_id"],
    }