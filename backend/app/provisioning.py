"""Bank provisioning: mint a bank's token identities via the token CA.

The central bank controls the token CA (the idemix issuer trusted by the
chaincode params), so provisioning generates, per bank:
  - the owner node's FSC identity (`fsc owner{k}`) — the node's own credential;
  - the pool wallet keys (`pool_{code}_w1..wN`) — assigned to customers at
    onboarding.

Banks are created at runtime (`POST /api/v1/banks`); nothing is pre-seeded.
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import object_session

from .models import Bank, OnboardingApplication
from .paths import BIN, REPO_ROOT, TOKEN_SERVICES

TOKEN_CA_URL = os.getenv("SWORNA_TOKEN_CA", "http://localhost:27054")
TOKEN_CA_ADMIN = os.getenv("SWORNA_TOKEN_CA_ADMIN", "admin:adminpw")
KEYS_DIR = Path(TOKEN_SERVICES) / "keys"
CA_CLIENT_HOME = Path(
    os.getenv("SWORNA_CA_CLIENT_HOME", str(Path(TOKEN_SERVICES) / ".ca-client"))
)


class ProvisioningError(RuntimeError):
    pass


def _run(*args: str) -> str:
    proc = subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        timeout=90,
        env={
            "PATH": f"{BIN}:{os.environ.get('PATH', '')}",
            "FABRIC_CA_CLIENT_HOME": str(CA_CLIENT_HOME),
        },
    )
    if proc.returncode != 0:
        raise ProvisioningError(f"{args[0]} failed: {proc.stderr.strip()[-500:]}")
    return proc.stdout


def ensure_ca_admin() -> None:
    """Enroll the token-CA admin once; register calls require an enrolled client."""
    signcert = CA_CLIENT_HOME / "msp" / "signcerts" / "cert.pem"
    if signcert.exists():
        return
    CA_CLIENT_HOME.mkdir(parents=True, exist_ok=True)
    _run("fabric-ca-client", "enroll", "-u", f"http://{TOKEN_CA_ADMIN}@{TOKEN_CA_URL.removeprefix('http://')}")


def owner_fsc_msp_path(owner_node: str) -> Path:
    return KEYS_DIR / owner_node / "fsc" / "msp"


def ensure_owner_identity(bank: Bank) -> bool:
    """Enroll the bank's FSC node identity (`fsc owner{k}`) if missing.

    The owner conf references this identity (its P2P credential), so it must
    exist before the bank's bundle is exported. Returns True if enrolled now.
    """
    msp = owner_fsc_msp_path(bank.owner_node)
    if (msp / "signcerts" / "cert.pem").exists():
        return False

    ensure_ca_admin()
    keystore = msp / "keystore"
    keystore.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_urlsafe(12)
    _run(
        "fabric-ca-client", "register", "-u", TOKEN_CA_URL,
        "--id.name", f"fsc{bank.owner_node}", "--id.secret", secret,
        "--id.type", "client",
    )
    _run(
        "fabric-ca-client", "enroll", "-u",
        f"http://fsc{bank.owner_node}:{secret}@{TOKEN_CA_URL.removeprefix('http://')}",
        "-M", str(msp),
    )
    # the owner conf references the key under a fixed name
    for f in keystore.iterdir():
        if f.name != "priv_sk":
            shutil.move(str(f), str(keystore / "priv_sk"))
            break
    return True


def _wallet_index(wid: str, bank_code: str) -> int | None:
    prefix = f"pool_{bank_code}_w"
    if wid.startswith(prefix):
        tail = wid.removeprefix(prefix)
        if tail.isdigit():
            return int(tail)
    return None


def pool_wallet_ids(bank: Bank) -> list[str]:
    """Deterministic pool wallet ids for a bank: pool_{code}_w1..w{pool_size}.

    `pool_{code}_w1` is reserved exclusively as the bank's Master Reserve Vault;
    `w2..w{pool_size}` are customer wallets. The bank's owner conf declares the
    same ids, so the CB does not need the conf file to provision any bank.
    """
    return [f"pool_{bank.code}_w{i}" for i in range(1, bank.pool_size + 1)]


def wallet_msp_path(owner_node: str, wallet_id: str) -> Path:
    return KEYS_DIR / owner_node / "wallet" / wallet_id / "msp"


def generate_wallet(owner_node: str, wallet_id: str) -> Path:
    """Register + enroll one idemix wallet at the token CA."""
    ensure_ca_admin()
    secret = secrets.token_urlsafe(12)
    path = wallet_msp_path(owner_node, wallet_id)
    _run(
        "fabric-ca-client", "register", "-u", TOKEN_CA_URL,
        "--id.name", wallet_id, "--id.secret", secret,
        "--id.type", "client", "--enrollment.type", "idemix",
        "--idemix.curve", "gurvy.Bn254",
    )
    _run(
        "fabric-ca-client", "enroll", "-u",
        f"http://{wallet_id}:{secret}@{TOKEN_CA_URL.removeprefix('http://')}",
        "-M", str(path), "--enrollment.type", "idemix", "--idemix.curve", "gurvy.Bn254",
    )
    return path


def provision_wallet_pool(bank: Bank) -> None:
    """Mint everything a new bank needs from the token CA: its FSC identity
    plus the reserve wallet (w1) and customer pool wallet keys (w2..wN)."""
    declared = pool_wallet_ids(bank)
    if not declared:
        raise ProvisioningError(f"bank {bank.name} has an empty wallet pool")

    ensure_owner_identity(bank)

    reserve_wid = f"pool_{bank.code}_w1"
    used = set(bank.wallet_pool.get("used", []))
    used.add(reserve_wid)
    free = [w for w in declared if w not in used]

    for wid in [reserve_wid, *free]:
        msp = wallet_msp_path(bank.owner_node, wid)
        if not (msp / "user" / "SignerConfig").exists():
            generate_wallet(bank.owner_node, wid)

    bank.wallet_pool = {"used": sorted(used), "free": free}
    bank.pool_size = len(declared)


def replenish_wallet_pool(bank: Bank, batch_size: int = 25) -> int:
    """Mint additional idemix wallets to expand the bank's pool.

    New ids continue the deterministic `pool_{code}_wN` sequence; wallets that
    already exist at the token CA are reused. The bank's join bundle is
    deleted so the next credentials fetch re-exports a tarball containing the
    new wallets, and the onboarding application's pool_size snapshot is kept
    in sync so the bank renders its owner conf with the expanded pool.
    """
    reserve_wid = f"pool_{bank.code}_w1"
    used = set(bank.wallet_pool.get("used", []))
    used.add(reserve_wid)
    existing_free = [w for w in bank.wallet_pool.get("free", []) if w != reserve_wid and w not in used]

    existing_indices = [1]
    for wid in used | set(existing_free):
        idx = _wallet_index(wid, bank.code)
        if idx is not None:
            existing_indices.append(idx)
    start_idx = max(existing_indices) + 1

    new_wallets = [
        f"pool_{bank.code}_w{i}"
        for i in range(start_idx, start_idx + batch_size)
    ]
    ensure_owner_identity(bank)
    for wid in [reserve_wid, *new_wallets]:
        msp = wallet_msp_path(bank.owner_node, wid)
        if not (msp / "user" / "SignerConfig").exists():
            generate_wallet(bank.owner_node, wid)

    bank.wallet_pool = {
        "used": sorted(used),
        "free": existing_free + new_wallets,
    }
    bank.pool_size = max(bank.pool_size, start_idx + batch_size - 1)

    bundle = REPO_ROOT / "dist-bank-bundles" / f"bank{bank.code}.tar.gz"
    bundle.unlink(missing_ok=True)

    session = object_session(bank)
    app = session.scalar(
        select(OnboardingApplication).where(OnboardingApplication.bank_code == bank.code)
    )
    if app is not None:
        app.pool_size = bank.pool_size
    return len(new_wallets)


def assign_wallet(
    bank: Bank, auto_replenish_threshold: int = 5, batch_size: int = 25
) -> str:
    """Take the next free wallet from the pool, minting more when low.

    Auto-replenishes whenever the free count drops to the threshold, so
    customer onboarding never fails with "no free wallets". If replenishment
    fails (e.g. token CA unreachable) but free wallets remain, the assignment
    still succeeds.
    """
    reserve_wid = f"pool_{bank.code}_w1"
    free = [w for w in bank.wallet_pool.get("free", []) if w != reserve_wid]
    if len(free) <= auto_replenish_threshold:
        try:
            replenish_wallet_pool(bank, batch_size=batch_size)
            free = [w for w in bank.wallet_pool.get("free", []) if w != reserve_wid]
        except Exception as exc:
            if not free:
                raise ProvisioningError(
                    f"wallet pool exhausted and replenishment failed: {exc}"
                ) from exc

    if not free:
        raise ProvisioningError(
            f"bank {bank.name} has no free wallets; provision more"
        )
    wid = free.pop(0)
    used = set(bank.wallet_pool.get("used", []))
    used.add(reserve_wid)
    used.add(wid)
    bank.wallet_pool = {"used": sorted(used), "free": free}
    return wid