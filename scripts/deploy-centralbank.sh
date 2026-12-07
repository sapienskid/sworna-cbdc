#!/usr/bin/env bash
#
# Central-bank host deployment.
#
# The CB host owns ONLY the central-bank org: orderer, peer0.centralbank, the
# org1 + orderer CAs, the token CA, issuer/auditor, backend and CB portal.
# Each commercial bank self-provisions its own org + peer + owner on its own VM,
# is added to the settlement channel via scripts/onboard-bank.sh — all while
# this host stays up.
#
# Usage: ./scripts/deploy-centralbank.sh [--provision]
#   --provision   mint wallet pools for every registered bank (the registry
#                 starts EMPTY; create banks via POST /api/v1/banks first)
#
# After banks are onboarded (onboard-bank.sh) run scripts/commit-chaincode.sh
# to commit the chaincode endorsement policy.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$ROOT/bin:$PATH"
export FABRIC_CFG_PATH="$ROOT/config"
if [ -f "$ROOT/.env" ]; then set -a; . "$ROOT/.env"; set +a; fi
. "$ROOT/scripts/bank-hosts.sh"      # owner->host registry fallback
load_bank_hosts

PROVISION=0
for arg in "$@"; do
  case "$arg" in
    --provision) PROVISION=1 ;;
  esac
done

# Pre-create volume-mounted directories with user ownership
mkdir -p "$ROOT/token-services/keys/ca" "$ROOT/token-services/data/auditor" "$ROOT/token-services/data/issuer" "$ROOT/dist-bank-bundles"
if [ ! -w "$ROOT/token-services/keys" ]; then
  docker run --rm -v "$ROOT/token-services:/ts" busybox chmod -R 777 /ts/keys 2>/dev/null || true
fi
if [ ! -e /app ]; then
  docker run --rm -v /:/host busybox ln -s "$ROOT" /host/app 2>/dev/null || true
fi

cd "$ROOT/network"

echo "==> [1/5] Fabric network (central-bank org only, channel settlement)"
./network.sh up createChannel -ca

echo "==> [2/5] Token CA + CB token identities + public params (zkatdlog_pp.json)"
cd "$ROOT/token-services"
mkdir -p keys/ca
if [ ! -w keys ]; then
  docker run --rm -v "$ROOT/token-services:/ts" busybox chmod -R 777 /ts/keys 2>/dev/null || true
fi
docker compose -f compose-ca.yaml up -d          # token CA (idemix issuer)

# A fresh clone has no identities (keys/ is gitignored). Enroll CB FSC + wallet
# identities before building tokenchaincode so zkatdlog_pp.json matches the CA.
fresh_keys=0
if [ ! -d "$ROOT/token-services/keys/issuer/fsc" ] || [ ! -d "$ROOT/token-services/keys/issuer/iss" ] || [ ! -d "$ROOT/token-services/keys/ca-idemix" ]; then
  fresh_keys=1
fi
for i in $(seq 1 30); do
  if curl -sf http://localhost:27054/cainfo >/dev/null 2>&1; then break; fi
  sleep 2
done
"$ROOT/scripts/enroll-users.sh"

if [ "$fresh_keys" = "1" ] || [ ! -f "$ROOT/token-services/tokenchaincode/zkatdlog_pp.json" ]; then
  if command -v tokengen >/dev/null 2>&1; then
    echo "==> regenerating tokenchaincode/zkatdlog_pp.json via tokengen"
    tokengen gen dlog --base 300 --exponent 5 \
      --issuers "$ROOT/token-services/keys/issuer/iss/msp" \
      --idemix "$ROOT/token-services/keys/ca-idemix/msp" \
      --auditors "$ROOT/token-services/keys/auditor/aud/msp" \
      --output "$ROOT/token-services/tokenchaincode"
  elif command -v go >/dev/null 2>&1; then
    echo "==> regenerating tokenchaincode/zkatdlog_pp.json via go run tokengen"
    (cd "$ROOT/token-services/owner" && go run github.com/hyperledger-labs/fabric-token-sdk/cmd/tokengen gen dlog \
      --base 300 --exponent 5 \
      --issuers "$ROOT/token-services/keys/issuer/iss/msp" \
      --idemix "$ROOT/token-services/keys/ca-idemix/msp" \
      --auditors "$ROOT/token-services/keys/auditor/aud/msp" \
      --output "$ROOT/token-services/tokenchaincode")
  else
    echo "WARN: neither tokengen nor go found on host; using checked-in zkatdlog_pp.json" >&2
  fi
fi

echo "==> [3/5] Token chaincode installed + approved for the central-bank org"
cd "$ROOT/network"
./network.sh deployCCAAS -ccn tokenchaincode -ccp "$ROOT/token-services/tokenchaincode" -ccs 1

echo "==> [4/5] Token engine (issuer, auditor)"
cd "$ROOT/token-services"

# Render the engine confs (owner resolvers come from SWORNA_OWNERS; empty on a
# fresh CB — banks are onboarded at runtime and onboard-bank.sh re-renders).
echo "==> rendering engine confs"
for svc in auditor issuer; do
  OWNERS="${SWORNA_OWNERS:-}" \
    python3 "$ROOT/scripts/render-owner-conf.py" "$svc/conf/core.yaml.tpl" \
    > "$svc/conf/core.yaml"
done

COMPOSE_FILES="-f docker-compose.yaml"
if env | grep -q '^SWORNA_OWNER_.*_HOST='; then
  echo "   generating cross-host DNS override (owner hosts -> bank VMs)"
  python3 "$ROOT/scripts/gen-net-overrides.py" cb docker-compose.net.yaml
  COMPOSE_FILES="-f docker-compose.yaml -f docker-compose.net.yaml"
fi
docker compose $COMPOSE_FILES up -d --build issuer auditor

echo "==> [4/5] Banking backend + CB portal (Dockerized)"
BACKEND_PORT=8100
PORTAL_PORT=5273
cd "$ROOT"
docker compose -f docker-compose.cb.yaml up -d --build

if [ "$PROVISION" = "1" ]; then
  echo "==> [5/5] Provisioning wallet pools for registered banks"
  for i in $(seq 1 60); do
    if curl -sf "http://localhost:${BACKEND_PORT}/healthz" >/dev/null 2>&1; then break; fi
    sleep 2
  done
  TOKEN=$(curl -sf -X POST "http://localhost:${BACKEND_PORT}/api/v1/auth/login" \
    -H 'Content-Type: application/json' \
    -d '{"username":"cbadmin","password":"sworna-cb"}' | jq -r .token 2>/dev/null || true)
  codes=""
  if [ -n "$TOKEN" ]; then
    codes=$(curl -sf "http://localhost:${BACKEND_PORT}/api/v1/banks" -H "Authorization: Bearer $TOKEN" \
        | jq -r '.[].code' 2>/dev/null || true)
  fi
  if [ -z "$codes" ]; then
    echo "   registry is empty — no banks to provision."
    echo "   Create banks via POST /api/v1/banks (or the portal), then:"
    echo "     ./scripts/export-join-bundles.sh   # re-export their bundles"
  fi
  for code in $codes; do
    curl -sf -X POST "http://localhost:${BACKEND_PORT}/api/v1/admin/banks/$code/provision" \
      -H "Authorization: Bearer $TOKEN" \
      >/dev/null && echo "   provisioned bank $code" || echo "   (provision $code failed — retry from the CB portal)"
  done

fi

echo "==> exporting per-bank join bundles (token wallets + orderer public certs)"
"$ROOT/scripts/export-join-bundles.sh" || echo "   (export skipped — run scripts/export-join-bundles.sh once banks exist)"

echo
echo "Central-bank host ready."
echo "  portal   http://${SWORNA_CB_HOST:-localhost}:${PORTAL_PORT}   (login: cbadmin / sworna-cb)"
echo "  backend  http://${SWORNA_CB_HOST:-localhost}:${BACKEND_PORT}/docs"
echo
echo "Onboard a bank in ONE step (while this host stays up):"
echo
echo "  ./scripts/add-bank.sh <CODE>                 # bank on this VM (all-in-one demo)"
echo "  ./scripts/add-bank.sh <CODE> <BANK-VM-IP>    # bank on its own VM (driven over SSH)"
echo
echo "  That registers, provisions, syncs the repo, runs the bank's identity,"
echo "  admits it to the channel, joins + starts its services and commits the"
echo "  chaincode. Idempotent — re-run to resume. (The manual step-by-step path"
echo "  is documented in docs/SETUP.md §5-6.)"