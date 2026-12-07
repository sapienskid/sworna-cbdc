#!/usr/bin/env bash
#
# Commit (or upgrade) the token chaincode on the CB host with an OR endorsement
# policy over the central bank + every onboarded commercial bank.
#
# Upgrade-aware: if the chaincode is already committed, the sequence is
# incremented and the CB org re-approves before committing, so adding a new
# bank later is just: onboard-bank.sh -> bank join -> commit-chaincode.sh.
#
# Usage: ./scripts/commit-chaincode.sh [MSP1 MSP2 ...]
#   With no args, the bank list is read from the backend registry.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NETWORK="$ROOT/network"
cd "$NETWORK"
export PATH="$ROOT/bin:$PATH"
export FABRIC_CFG_PATH="$ROOT/config"

CHANNEL=settlement
CC_NAME=tokenchaincode

. scripts/envVar.sh
setGlobals 1
. "$ROOT/scripts/bank-hosts.sh"
load_bank_hosts

if [ "$#" -gt 0 ]; then
  BANK_MSP_LIST="$*"
else
  BACKEND="${SWORNA_BACKEND:-}"
  if [ -z "$BACKEND" ]; then
    if curl -sf http://localhost:8000/healthz >/dev/null 2>&1; then
      BACKEND="http://localhost:8000/api/v1"
    else
      BACKEND="http://localhost:8100/api/v1"
    fi
  fi
  CB_USER="${SWORNA_CB_ADMIN_USER:-cbadmin}"
  CB_PASS="${SWORNA_CB_ADMIN_PASSWORD:-sworna-cb}"
  TOKEN=$(curl -sf -X POST "$BACKEND/auth/login" \
    -H 'Content-Type: application/json' \
    -d "{\"username\":\"${CB_USER}\",\"password\":\"${CB_PASS}\"}" | jq -r .token)
  BANK_MSP_LIST=$(curl -sf "$BACKEND/banks" \
    -H "Authorization: Bearer $TOKEN" | jq -r '.[].msp_id' | sort)
fi

policy="OR('CentralBankMSP.peer'"
for msp in $BANK_MSP_LIST; do
  policy="$policy,'${msp}.peer'"
done
policy="$policy)"
echo "endorsement policy: $policy"

# Determine the next sequence + version from the committed definition.
committed_seq=$(peer lifecycle chaincode querycommitted --channelID "$CHANNEL" --name "$CC_NAME" \
  --output json 2>/dev/null | jq -r '.sequence // .chaincode_definitions[0].sequence // empty' || true)
if [ -n "$committed_seq" ]; then
  CC_SEQUENCE=$((committed_seq + 1))
  CC_VERSION="1.0"
  echo "chaincode is committed at sequence ${committed_seq}; upgrading to ${CC_SEQUENCE}"
else
  CC_SEQUENCE=1
  CC_VERSION="1.0"
  echo "chaincode not committed yet; committing at sequence 1"
fi

PACKAGE_ID=$(peer lifecycle chaincode queryinstalled --output json \
  | jq -r '.installed_chaincodes[] | select(.label | startswith("tokenchaincode_")) | .package_id' | head -1)
[ -n "$PACKAGE_ID" ] || { echo "ERROR: no tokenchaincode package installed on peer0.centralbank" >&2; exit 1; }

infoln "approving the definition for CentralBankMSP (v${CC_VERSION} seq ${CC_SEQUENCE})"
peer lifecycle chaincode approveformyorg -o localhost:7050 \
  --ordererTLSHostnameOverride orderer.sworna.example.com --tls --cafile "$ORDERER_CA" \
  --channelID "$CHANNEL" --name "$CC_NAME" --version "$CC_VERSION" --sequence "$CC_SEQUENCE" \
  --package-id "$PACKAGE_ID" --signature-policy "$policy" --init-required

# Approve on behalf of each onboarded bank peer
for msp in $BANK_MSP_LIST; do
  bank_org="$(echo "$msp" | sed 's/Bank/bank/;s/MSP//')"
  k=$(echo "$bank_org" | sed 's/bank//')
  bank_peer_port=$((9051 + 2000 * (k - 1)))
  org_dir="$NETWORK/organizations/peerOrganizations/${bank_org}.sworna.example.com"
  if [ -d "$org_dir" ]; then
    bank_pkg_id=$(CORE_PEER_LOCALMSPID="$msp" \
      CORE_PEER_ADDRESS="localhost:${bank_peer_port}" \
      CORE_PEER_MSPCONFIGPATH="$org_dir/users/Admin@${bank_org}.sworna.example.com/msp" \
      CORE_PEER_TLS_ROOTCERT_FILE="$org_dir/tlsca/tlsca.${bank_org}.sworna.example.com-cert.pem" \
      peer lifecycle chaincode queryinstalled --output json 2>/dev/null \
      | jq -r '.installed_chaincodes[] | select(.label | startswith("tokenchaincode_")) | .package_id' | head -1)
    [ -n "$bank_pkg_id" ] || bank_pkg_id="$PACKAGE_ID"

    infoln "approving definition for ${msp} (v${CC_VERSION} seq ${CC_SEQUENCE}) with package ${bank_pkg_id}"
    CORE_PEER_LOCALMSPID="$msp" \
    CORE_PEER_ADDRESS="localhost:${bank_peer_port}" \
    CORE_PEER_MSPCONFIGPATH="$org_dir/users/Admin@${bank_org}.sworna.example.com/msp" \
    CORE_PEER_TLS_ROOTCERT_FILE="$org_dir/tlsca/tlsca.${bank_org}.sworna.example.com-cert.pem" \
    peer lifecycle chaincode approveformyorg -o localhost:7050 \
      --ordererTLSHostnameOverride orderer.sworna.example.com --tls --cafile "$ORDERER_CA" \
      --channelID "$CHANNEL" --name "$CC_NAME" --version "$CC_VERSION" --sequence "$CC_SEQUENCE" \
      --package-id "$bank_pkg_id" --signature-policy "$policy" --init-required || true
  fi
done

# Build peerAddresses and tlsRootCertFiles list for all onboarded peers
PEER_FLAGS=(--peerAddresses localhost:7051 --tlsRootCertFiles "$PEER0_ORG1_CA")
for msp in $BANK_MSP_LIST; do
  bank_org="$(echo "$msp" | sed 's/Bank/bank/;s/MSP//')"
  k=$(echo "$bank_org" | sed 's/bank//')
  bank_peer_port=$((9051 + 2000 * (k - 1)))
  host_var="SWORNA_OWNER_OWNER${k}_HOST"
  bank_host="${!host_var:-localhost}"
  tls_cert="$NETWORK/organizations/peerOrganizations/${bank_org}.sworna.example.com/tlsca/tlsca.${bank_org}.sworna.example.com-cert.pem"
  if [ -f "$tls_cert" ]; then
    PEER_FLAGS+=(--peerAddresses "${bank_host}:${bank_peer_port}" --tlsRootCertFiles "$tls_cert")
  fi
done

infoln "committing chaincode ${CC_NAME} v${CC_VERSION} seq ${CC_SEQUENCE} on '${CHANNEL}' across peers: ${PEER_FLAGS[*]}"
peer lifecycle chaincode commit -o localhost:7050 \
  --ordererTLSHostnameOverride orderer.sworna.example.com --tls --cafile "$ORDERER_CA" \
  --channelID "$CHANNEL" --name "$CC_NAME" --version "$CC_VERSION" --sequence "$CC_SEQUENCE" \
  --signature-policy "$policy" --init-required "${PEER_FLAGS[@]}"

infoln "committed. querying the committed definition:"
peer lifecycle chaincode querycommitted --channelID "$CHANNEL" --name "$CC_NAME"

infoln "initializing public parameters via chaincode Init..."
peer chaincode invoke -o localhost:7050 \
  --ordererTLSHostnameOverride orderer.sworna.example.com --tls --cafile "$ORDERER_CA" \
  -C "$CHANNEL" --name "$CC_NAME" --isInit -c '{"Args":["init"]}' \
  "${PEER_FLAGS[@]}" --waitForEvent