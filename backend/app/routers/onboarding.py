"""Institutional Commercial Bank Onboarding & Admission Router.

Implements the production-grade 4-stage admission pipeline:
1. Bank submits application with public MSP JSON (POST /onboarding/apply)
2. Central Bank reviews pending applications (GET /onboarding/applications)
3. Central Bank Monetary Officer verifies & sets limits (POST /onboarding/{code}/verify-monetary)
4. Central Bank CISO/Admin approves security & admits to channel (POST /onboarding/{code}/approve-admission)
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_session
from ..deps import cb_admin, cb_mint
from ..models import Bank, OnboardingApplication, User, utcnow
from ..paths import NETWORK_HOME, REPO_ROOT
from ..provisioning import ProvisioningError, provision_wallet_pool
from ..schemas import (
    BankCredentialsRead,
    MonetaryApprovalRequest,
    OnboardingApplicationCreate,
    OnboardingApplicationRead,
    SecurityApprovalRequest,
)
from ..security import hash_password

router = APIRouter(prefix="/api/v1/onboarding", tags=["onboarding"])


def _upsert_bank_hosts(hosts_env: Path, updates: dict[str, str]) -> dict[str, str]:
    """Read, update, and rewrite network/bank-hosts.env without duplicate keys."""
    existing: dict[str, str] = {}
    if hosts_env.is_file():
        for raw in hosts_env.read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                existing[k] = v
    existing.update({k: v for k, v in updates.items() if v})
    hosts_env.parent.mkdir(parents=True, exist_ok=True)
    hosts_env.write_text(
        "".join(f"{k}={v}\n" for k, v in existing.items()),
        encoding="utf-8",
    )
    return existing


@router.post("/apply", response_model=OnboardingApplicationRead, status_code=201)
def apply_for_onboarding(
    body: OnboardingApplicationCreate,
    session: Session = Depends(get_session),
):
    """Stage 1: Commercial Bank submits signed admission request (idempotent while pending)."""
    existing_app = session.scalar(
        select(OnboardingApplication).where(OnboardingApplication.bank_code == body.bank_code)
    )
    if existing_app:
        if existing_app.status == "approved":
            raise HTTPException(409, f"Bank {body.bank_code} is already approved")
        # Update endpoints/public MSP if re-submitted before final approval
        existing_app.legal_name = body.legal_name
        existing_app.peer_endpoint = body.peer_endpoint
        existing_app.ca_endpoint = body.ca_endpoint
        existing_app.portal_url = body.portal_url
        existing_app.pool_size = body.pool_size
        if body.public_msp_json:
            existing_app.public_msp_json = body.public_msp_json
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise HTTPException(409, f"Bank legal_name '{body.legal_name}' already registered") from exc
        session.refresh(existing_app)
        app = existing_app
    else:
        app = OnboardingApplication(
            bank_code=body.bank_code,
            legal_name=body.legal_name,
            msp_id=body.msp_id,
            owner_node=body.owner_node,
            peer_endpoint=body.peer_endpoint,
            ca_endpoint=body.ca_endpoint,
            portal_url=body.portal_url,
            public_msp_json=body.public_msp_json,
            pool_size=body.pool_size,
            status="submitted",
        )
        session.add(app)
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise HTTPException(409, f"Bank code '{body.bank_code}' or legal_name '{body.legal_name}' already registered") from exc
        session.refresh(app)

    # Auto-admit mode (e.g. for workshop or zero-touch deployments)
    if os.getenv("SWORNA_AUTO_ADMIT", "0") == "1" and app.status != "approved":
        _execute_monetary_approval(app, MonetaryApprovalRequest(), "system", session)
        _execute_security_approval(app, SecurityApprovalRequest(approve=True), "system", session)

    return app


@router.get("/peers")
def list_approved_peers(session: Session = Depends(get_session)):
    """Public peer routing metadata for approved banks (no credentials or PII)."""
    apps = session.scalars(
        select(OnboardingApplication)
        .where(OnboardingApplication.status == "approved")
        .order_by(OnboardingApplication.bank_code)
    ).all()
    return [
        {
            "bank_code": a.bank_code,
            "owner_node": a.owner_node,
            "peer_endpoint": a.peer_endpoint,
            "status": a.status,
        }
        for a in apps
    ]


@router.get("/applications", response_model=list[OnboardingApplicationRead])
def list_applications(
    user: User = Depends(cb_admin),
    session: Session = Depends(get_session),
):
    """Central Bank compliance list of admission applications."""
    return session.scalars(select(OnboardingApplication).order_by(OnboardingApplication.created_at.desc())).all()


@router.get("/applications/{code}", response_model=OnboardingApplicationRead)
def get_application(
    code: str,
    session: Session = Depends(get_session),
):
    app = session.scalar(select(OnboardingApplication).where(OnboardingApplication.bank_code == code))
    if not app:
        raise HTTPException(404, f"No application for bank code {code}")
    return app


def _execute_monetary_approval(
    app: OnboardingApplication,
    body: MonetaryApprovalRequest,
    officer_username: str,
    session: Session,
) -> OnboardingApplication:
    app.monetary_officer = officer_username
    app.monetary_approved_at = utcnow()
    app.interbank_limit_minor = body.interbank_limit_minor
    app.status = "verified_monetary"
    session.commit()
    session.refresh(app)
    return app


def _execute_security_approval(
    app: OnboardingApplication,
    body: SecurityApprovalRequest,
    officer_username: str,
    session: Session,
) -> OnboardingApplication:
    if not body.approve:
        app.status = "rejected"
        app.rejection_reason = body.rejection_reason or "Rejected by security officer"
        session.commit()
        session.refresh(app)
        return app

    # Enforce Four-Eyes Principle: Monetary verification must occur before security approval!
    if not app.monetary_approved_at:
        raise HTTPException(400, "Four-Eyes Principle violation: Monetary Officer approval required before admission")

    app.security_officer = officer_username
    app.security_approved_at = utcnow()

    # 1. Write the bank's public MSP definition to network/
    k = int(app.bank_code)
    bank_org = f"bank{k}"
    network_dir = Path(NETWORK_HOME)
    network_dir.mkdir(parents=True, exist_ok=True)
    org_file = network_dir / f"{bank_org}-org.json"
    if app.public_msp_json:
        with open(org_file, "w") as f:
            json.dump(app.public_msp_json, f, indent=2)

    # 2. Record bank host and full SWORNA_OWNERS list in bank-hosts.env
    active_owners = [
        b.owner_node
        for b in session.scalars(select(Bank).order_by(Bank.code)).all()
    ]
    if app.owner_node not in active_owners:
        active_owners.append(app.owner_node)
    host_updates: dict[str, str] = {"SWORNA_OWNERS": " ".join(active_owners)}
    if app.peer_endpoint:
        host_part = app.peer_endpoint.split(":")[0]
        if host_part not in ("127.0.0.1", "localhost"):
            host_updates[f"SWORNA_OWNER_OWNER{k}_HOST"] = host_part
    hosts_env_map = _upsert_bank_hosts(network_dir / "bank-hosts.env", host_updates)

    # 3. Create or activate the Bank record in the database
    bank = session.scalar(select(Bank).where(Bank.code == app.bank_code))
    if not bank:
        bank = Bank(
            code=app.bank_code,
            name=app.legal_name,
            msp_id=app.msp_id,
            owner_node=app.owner_node,
            portal_url=app.portal_url,
            status="active",
            permissions={
                "can_redeem": True,
                "interbank_limit_minor": app.interbank_limit_minor,
                "redeem_limit_minor": 0,
            },
            pool_size=app.pool_size,
            wallet_pool={"used": [], "free": []},
            joined_at=utcnow(),
        )
        session.add(bank)
    else:
        bank.name = app.legal_name
        bank.portal_url = app.portal_url
        bank.status = "active"
        bank.joined_at = bank.joined_at or utcnow()
        bank.pool_size = max(bank.pool_size, app.pool_size)
        bank.permissions = {
            **bank.permissions,
            "interbank_limit_minor": app.interbank_limit_minor,
        }

    # Ensure bank staff user exists
    staff_user = f"bank{k}_admin"
    if not session.scalar(select(User).where(User.username == staff_user)):
        session.add(
            User(
                username=staff_user,
                password_hash=hash_password("sworna-bank"),
                role="bank_staff",
                bank_code=app.bank_code,
            )
        )
    session.flush()

    # 4. Provision the Idemix token wallet pool & FSC node identity for the bank
    skip_onchain = os.getenv("SWORNA_SKIP_ONCHAIN_ADMISSION", "0") == "1"
    skip_provision = os.getenv("SWORNA_SKIP_PROVISIONING", "1" if skip_onchain else "0") == "1"
    if not skip_provision:
        try:
            provision_wallet_pool(bank)
        except ProvisioningError as exc:
            session.rollback()
            raise HTTPException(502, f"Token CA provisioning failed: {exc}") from exc

    # 5. Admit the org to the Fabric channel if on-chain script exists
    script_env = {**os.environ, **hosts_env_map}
    onboard_script = REPO_ROOT / "scripts" / "onboard-bank.sh"
    if not skip_onchain and onboard_script.exists() and org_file.exists():
        proc = subprocess.run(
            [str(onboard_script), app.msp_id, str(org_file)],
            cwd=str(REPO_ROOT),
            env=script_env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            session.rollback()
            raise HTTPException(
                502, f"On-chain channel admission failed: {proc.stderr.strip()[-500:]}"
            )

    app.status = "approved"
    session.commit()
    session.refresh(bank)
    session.refresh(app)

    # 6. Export join bundle
    export_script = REPO_ROOT / "scripts" / "export-join-bundles.sh"
    if not skip_provision and export_script.exists():
        proc = subprocess.run(
            [str(export_script)], cwd=str(REPO_ROOT), env=script_env, capture_output=True, text=True
        )
        if proc.returncode != 0:
            raise HTTPException(
                502, f"Join bundle export failed: {proc.stderr.strip()[-500:]}"
            )

    # 7. Auto-commit chaincode endorsement policy with new bank
    commit_script = REPO_ROOT / "scripts" / "commit-chaincode.sh"
    if not skip_onchain and commit_script.exists():
        proc = subprocess.run(
            [str(commit_script)], cwd=str(REPO_ROOT), env=script_env, capture_output=True, text=True
        )
        if proc.returncode != 0:
            raise HTTPException(
                502, f"Chaincode policy commit failed: {proc.stderr.strip()[-500:]}"
            )

    return app


@router.post("/applications/{code}/verify-monetary", response_model=OnboardingApplicationRead)
def verify_monetary_policy(
    code: str,
    body: MonetaryApprovalRequest,
    user: User = Depends(cb_mint),
    session: Session = Depends(get_session),
):
    """Stage 3A: Central Bank Monetary Officer reviews reserve quota & interbank limits."""
    app = session.scalar(select(OnboardingApplication).where(OnboardingApplication.bank_code == code))
    if not app:
        raise HTTPException(404, f"No application for bank code {code}")
    if app.status not in ("submitted", "verified_monetary"):
        raise HTTPException(400, f"Cannot verify monetary policy for application in status '{app.status}'")
    return _execute_monetary_approval(app, body, user.username, session)


@router.post("/applications/{code}/approve-admission", response_model=OnboardingApplicationRead)
def approve_and_admit(
    code: str,
    body: SecurityApprovalRequest,
    user: User = Depends(cb_admin),
    session: Session = Depends(get_session),
):
    """Stage 3B: Central Bank CISO/Admin verifies security & commits on-chain channel delta."""
    app = session.scalar(select(OnboardingApplication).where(OnboardingApplication.bank_code == code))
    if not app:
        raise HTTPException(404, f"No application for bank code {code}")
    if app.status in ("approved", "rejected"):
        raise HTTPException(400, f"Cannot approve/reject application in status '{app.status}'")
    return _execute_security_approval(app, body, user.username, session)


@router.post("/applications/{code}/admit-fast", response_model=OnboardingApplicationRead)
def fast_admit(
    code: str,
    user: User = Depends(cb_admin),
    session: Session = Depends(get_session),
):
    """1-Click admission: performs monetary verification + security approval in one step."""
    app = session.scalar(select(OnboardingApplication).where(OnboardingApplication.bank_code == code))
    if not app:
        raise HTTPException(404, f"No application for bank code {code}")
    if app.status in ("approved", "rejected"):
        raise HTTPException(400, f"Cannot fast-admit application in status '{app.status}'")
    _execute_monetary_approval(app, MonetaryApprovalRequest(), user.username, session)
    return _execute_security_approval(app, SecurityApprovalRequest(approve=True), user.username, session)


@router.get("/applications/{code}/credentials", response_model=BankCredentialsRead)
def get_credentials(
    code: str,
    session: Session = Depends(get_session),
):
    """Securely stream minted Idemix keys + Orderer TLS certificates to approved bank node."""
    app = session.scalar(select(OnboardingApplication).where(OnboardingApplication.bank_code == code))
    if not app:
        raise HTTPException(404, f"No application for bank code {code}")
    if app.status != "approved":
        raise HTTPException(400, f"Bank {code} is not approved yet (status: {app.status})")

    bundle_file = REPO_ROOT / "dist-bank-bundles" / f"bank{code}.tar.gz"
    if not bundle_file.exists():
        export_script = REPO_ROOT / "scripts" / "export-join-bundles.sh"
        if export_script.exists():
            subprocess.run([str(export_script)], cwd=str(REPO_ROOT), capture_output=True, text=True)

    if not bundle_file.exists():
        raise HTTPException(500, f"Credential bundle for bank {code} not found")

    import base64
    bundle_b64 = base64.b64encode(bundle_file.read_bytes()).decode("utf-8")
    return BankCredentialsRead(
        bank_code=code,
        owner_node=app.owner_node,
        bundle_base64=bundle_b64,
    )

