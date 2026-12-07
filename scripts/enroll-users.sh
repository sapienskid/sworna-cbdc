#!/usr/bin/env bash
#
# enroll-users.sh — enroll the Central Bank's own token identities.
#
# The CB host runs three FSC token services (issuer, auditor, and — once banks
# are onboarded — one owner per bank). Each needs an X.509 signing identity from
# the token CA (the Idemix issuer), mounted at token-services/keys/<node>/fsc/msp.
#
# This script is idempotent: a node whose signcert already exists is skipped, so
# it is safe to re-run after adding a bank.
#
# Usage: ./scripts/enroll-users.sh [issuer auditor owner1 owner2 ...]
#        (no args = issuer + auditor only, i.e. a fresh single-host CB)
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
export PATH="$ROOT/bin:$PATH"

# deploy-centralbank.sh invokes this from a subshell whose PATH may not include
# bin/, so resolve the binaries to absolute paths up front.
FABRIC_CA_CLIENT="$(command -v fabric-ca-client || echo "$ROOT/bin/fabric-ca-client")"
if [ ! -x "$FABRIC_CA_CLIENT" ]; then
  echo "ERROR: fabric-ca-client not found (looked in PATH and $ROOT/bin)" >&2
  exit 1
fi

TOKEN_CA_HOST="${SWORNA_TOKEN_CA_HOST:-127.0.0.1}"
TOKEN_CA_PORT="${SWORNA_TOKEN_CA_PORT:-27054}"
TOKEN_CA_URL="http://${TOKEN_CA_HOST}:${TOKEN_CA_PORT}"
CA_ADMIN="${SWORNA_TOKEN_CA_ADMIN:-admin}"
CA_ADMIN_PW="${SWORNA_TOKEN_CA_ADMIN_PW:-adminpw}"
CA_CLIENT_HOME="$ROOT/token-services/keys/ca"

NODES=("$@")
[ ${#NODES[@]} -eq 0 ] && NODES=(issuer auditor)

log() { echo "==> $*"; }

# The token CA must be up and answering before we can enroll against it.
log "waiting for token CA at ${TOKEN_CA_URL}"
for _ in $(seq 1 60); do
  if curl -sf "${TOKEN_CA_URL}/cainfo" >/dev/null 2>&1; then break; fi
  sleep 2
done
if ! curl -sf "${TOKEN_CA_URL}/cainfo" >/dev/null 2>&1; then
  echo "ERROR: token CA is not reachable at ${TOKEN_CA_URL}" >&2
  exit 1
fi

export FABRIC_CA_CLIENT_HOME="$CA_CLIENT_HOME"

# Enroll the CA admin once — every `register` below needs an enrolled client.
if [ ! -f "$CA_CLIENT_HOME/msp/signcerts/cert.pem" ]; then
  log "enrolling token-CA admin"
  mkdir -p "$CA_CLIENT_HOME"
  "$FABRIC_CA_CLIENT" enroll -u "http://${CA_ADMIN}:${CA_ADMIN_PW}@${TOKEN_CA_HOST}:${TOKEN_CA_PORT}"
else
  log "token-CA admin already enrolled"
fi

for node in "${NODES[@]}"; do
  msp="$ROOT/token-services/keys/${node}/fsc/msp"
  if [ -f "$msp/signcerts/cert.pem" ]; then
    log "${node}: identity already present — skipping"
    continue
  fi

  log "${node}: registering + enrolling FSC identity"
  secret="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 16)"
  mkdir -p "$msp/keystore"

  "$FABRIC_CA_CLIENT" register -u "$TOKEN_CA_URL" \
    --id.name "fsc${node}" --id.secret "$secret" --id.type client

  "$FABRIC_CA_CLIENT" enroll \
    -u "http://fsc${node}:${secret}@${TOKEN_CA_HOST}:${TOKEN_CA_PORT}" \
    -M "$msp"

  # The FSC conf expects the key under the fixed name `priv_sk`.
  for f in "$msp"/keystore/*; do
    [ "$(basename "$f")" = "priv_sk" ] && continue
    mv "$f" "$msp/keystore/priv_sk"
    break
  done

  log "${node}: enrolled -> ${msp}"
done

# Non-anonymous wallet identities required by issuer/auditor and tokengen
for role_entry in "issuer:issuer/iss/msp" "auditor:auditor/aud/msp"; do
  id_name="${role_entry%%:*}"
  msp="$ROOT/token-services/keys/${role_entry#*:}"
  if [ -f "$msp/signcerts/cert.pem" ]; then
    log "${id_name} wallet: already present — skipping"
    continue
  fi
  log "${id_name} wallet: registering + enrolling"
  secret="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 16)"
  "$FABRIC_CA_CLIENT" register -u "$TOKEN_CA_URL" \
    --id.name "$id_name" --id.secret "$secret" --id.type client || true
  "$FABRIC_CA_CLIENT" enroll \
    -u "http://${id_name}:${secret}@${TOKEN_CA_HOST}:${TOKEN_CA_PORT}" \
    -M "$msp"
  log "${id_name} wallet: enrolled -> ${msp}"
done

# Bootstrap Idemix credential so tokengen can pin this CA's IdemixIssuerPK
idemix_msp="$ROOT/token-services/keys/ca-idemix/msp"
if [ ! -f "$idemix_msp/user/SignerConfig" ]; then
  log "ca-idemix: registering + enrolling bootstrap idemix wallet"
  secret="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 16)"
  "$FABRIC_CA_CLIENT" register -u "$TOKEN_CA_URL" \
    --id.name "ca_idemix_bootstrap" --id.secret "$secret" --id.type client || true
  "$FABRIC_CA_CLIENT" enroll \
    -u "http://ca_idemix_bootstrap:${secret}@${TOKEN_CA_HOST}:${TOKEN_CA_PORT}" \
    --enrollment.type idemix --idemix.curve gurvy.Bn254 \
    -M "$idemix_msp"
fi

log "token identities ready: ${NODES[*]}"
