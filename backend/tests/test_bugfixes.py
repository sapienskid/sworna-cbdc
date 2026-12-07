"""Regression unit tests covering backend bug fixes (no live Fabric stack needed)."""
from __future__ import annotations

import os
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TMP = Path(tempfile.mkdtemp(prefix="sworna-bugfix-"))
(_TMP / "network").mkdir(parents=True, exist_ok=True)
os.environ.setdefault("SWORNA_REPO_ROOT", str(_TMP))
os.environ.setdefault("SWORNA_NETWORK_HOME", str(_TMP / "network"))
os.environ.setdefault("SWORNA_DB_URL", f"sqlite:///{_TMP / 'bugfix.db'}")
os.environ.setdefault("SWORNA_AUTO_ADMIT", "0")
os.environ.setdefault("SWORNA_SKIP_ONCHAIN_ADMISSION", "1")

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import owner_urls, provisioning
from app.database import SessionLocal, engine
from app.main import app
from app.models import Account, Bank, Base, User
from app.schemas import TransferRequest
from app.security import hash_password
from app.token_client import TokenClient, TokenServiceError


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as s:
        s.add_all([
            User(username="cbadmin", password_hash=hash_password("sworna-cb"), role="cb_admin"),
            User(username="cbmint", password_hash=hash_password("sworna-cb"), role="cb_mint_officer"),
            User(username="cbaudit", password_hash=hash_password("sworna-cb"), role="cb_auditor"),
            Bank(
                code="001",
                name="Test Bank",
                msp_id="Bank1MSP",
                owner_node="owner1",
                status="registered",
                pool_size=3,
                wallet_pool={"used": ["pool_001_w1"], "free": ["pool_001_w2", "pool_001_w3"]},
            ),
            User(username="bank1_admin", password_hash=hash_password("sworna-bank"), role="bank_staff", bank_code="001"),
        ])
        s.commit()


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def test_activate_bank_sets_joined_at(client: TestClient):
    headers = _login(client, "cbadmin", "sworna-cb")
    resp = client.patch("/api/v1/banks/001/status", headers=headers, json={"status": "active"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "active"
    assert resp.json()["joined_at"] is not None


def test_reserve_wallet_w1_never_assigned_and_replenish_no_dups(monkeypatch, tmp_path):
    monkeypatch.setattr(provisioning, "KEYS_DIR", tmp_path / "keys")
    monkeypatch.setattr(provisioning, "ensure_owner_identity", lambda bank: False)
    monkeypatch.setattr(provisioning, "generate_wallet", lambda node, wid: tmp_path / wid)

    with SessionLocal() as s:
        bank = Bank(
            code="009",
            name="Bank Nine",
            msp_id="Bank9MSP",
            owner_node="owner9",
            pool_size=3,
            wallet_pool={"used": [], "free": []},
        )
        s.add(bank)
        s.commit()

        provisioning.provision_wallet_pool(bank)
        assert "pool_009_w1" in bank.wallet_pool["used"]
        assert "pool_009_w1" not in bank.wallet_pool["free"]
        assert bank.wallet_pool["free"] == ["pool_009_w2", "pool_009_w3"]

        assigned = provisioning.assign_wallet(bank, auto_replenish_threshold=0, batch_size=2)
        assert assigned == "pool_009_w2"
        assigned2 = provisioning.assign_wallet(bank, auto_replenish_threshold=0, batch_size=2)
        assert assigned2 == "pool_009_w3"
        # Pool now empty -> replenishes w4, w5 without repeating w1..w3
        assigned3 = provisioning.assign_wallet(bank, auto_replenish_threshold=0, batch_size=2)
        assert assigned3 == "pool_009_w4"
        assert bank.pool_size == 5
        assert len(set(bank.wallet_pool["used"]) | set(bank.wallet_pool["free"])) == 5


def test_subcent_amount_rejected():
    with pytest.raises(ValidationError):
        TransferRequest(from_account="SWR-001-00000001", to_account="SWR-001-00000002", amount=Decimal("0.001"))
    ok = TransferRequest(from_account="SWR-001-00000001", to_account="SWR-001-00000002", amount=Decimal("0.01"))
    assert ok.amount == Decimal("0.01")


def test_rbac_cb_auditor_and_mint_officer(client: TestClient):
    audit_h = _login(client, "cbaudit", "sworna-cb")
    mint_h = _login(client, "cbmint", "sworna-cb")
    staff_h = _login(client, "bank1_admin", "sworna-bank")

    # Overview allowed for cb_auditor & cb_mint_officer
    with patch("app.routers.admin.token_client.balances", new=AsyncMock(return_value=0)):
        assert client.get("/api/v1/admin/overview", headers=audit_h).status_code == 200
        assert client.get("/api/v1/admin/overview", headers=mint_h).status_code == 200

    # Create account as bank staff
    acc_resp = client.post(
        "/api/v1/accounts",
        headers=staff_h,
        json={"full_name": "Alice Test", "username": "alice_t", "password": "password123"},
    )
    assert acc_resp.status_code == 201, acc_resp.text
    acc_num = acc_resp.json()["account_number"]

    # cb_auditor & cb_mint_officer cannot mutate retail accounts or send transfers
    assert client.patch(f"/api/v1/accounts/{acc_num}/status", headers=audit_h, json={"status": "frozen"}).status_code == 403
    assert client.post(
        "/api/v1/payments/transfer",
        headers=audit_h,
        json={"from_account": acc_num, "to_account": acc_num, "amount": "1.00"},
    ).status_code == 403
    assert client.post(
        "/api/v1/bank/deposit",
        headers=mint_h,
        json={"account_number": acc_num, "amount": "1.00"},
    ).status_code == 403


def test_deposit_and_withdraw_return_txlog_amount(client: TestClient):
    staff_h = _login(client, "bank1_admin", "sworna-bank")
    acc_resp = client.post(
        "/api/v1/accounts",
        headers=staff_h,
        json={"full_name": "Bob Test", "username": "bob_t", "password": "password123"},
    )
    acc_num = acc_resp.json()["account_number"]

    with patch("app.routers.registry.token_client.transfer", new=AsyncMock(return_value="tx-123")):
        dep = client.post("/api/v1/bank/deposit", headers=staff_h, json={"account_number": acc_num, "amount": "12.50"})
        assert dep.status_code == 200, dep.text
        assert Decimal(dep.json()["amount"]) == Decimal("12.50")
        assert "amount_minor" not in dep.json()

        wd = client.post("/api/v1/bank/withdraw", headers=staff_h, json={"account_number": acc_num, "amount": "2.50"})
        assert wd.status_code == 200, wd.text
        assert Decimal(wd.json()["amount"]) == Decimal("2.50")
        assert "amount_minor" not in wd.json()


def test_owner_urls_reads_host_env_and_file(monkeypatch, tmp_path):
    net = tmp_path / "network"
    net.mkdir()
    (net / "bank-hosts.env").write_text("SWORNA_OWNER_OWNER3_HOST=100.77.88.99\n")
    monkeypatch.setattr(owner_urls, "NETWORK_HOME", net)
    monkeypatch.delenv("SWORNA_OWNER_OWNER3_URL", raising=False)
    monkeypatch.delenv("SWORNA_OWNER_OWNER3_HOST", raising=False)
    assert owner_urls.owner_base_url("owner3") == "http://100.77.88.99:9400/api/v1"

    monkeypatch.setenv("SWORNA_OWNER_OWNER3_HOST", "10.0.0.5")
    assert owner_urls.owner_base_url("owner3") == "http://10.0.0.5:9400/api/v1"


@pytest.mark.anyio
async def test_token_client_wraps_http_and_json_errors():
    tc = TokenClient()
    with patch.object(tc._client, "get", new=AsyncMock(side_effect=httpx.ConnectError("down"))):
        with pytest.raises(TokenServiceError):
            await tc.balances("pool_001_w1", "owner1")

    bad_resp = httpx.Response(502, text="not json")
    with patch.object(tc._client, "get", new=AsyncMock(return_value=bad_resp)):
        with pytest.raises(TokenServiceError):
            await tc.auditor_history("pool_001_w1")
    await tc.aclose()
