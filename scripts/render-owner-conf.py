#!/usr/bin/env python3
"""Render FSC node conf templates by substituting @@PLACEHOLDER@@ values.

Serves all three node types:
  - owner   (token-services/owner/conf/core.yaml.tpl)
  - auditor (token-services/auditor/conf/core.yaml.tpl)
  - issuer  (token-services/issuer/conf/core.yaml.tpl)

Usage: render-owner-conf.py <template> [> output]

Env (only what the template needs):
  OWNER_NODE    owner{k}            OWNER_P2P      this node's P2P port
  BANK_ORG      bank{k}             BANK_MSP       Bank{k}MSP
  PEER_PORT     bank peer port      BANK_CODE      3-digit code
  POOL_SIZE     wallet pool size (default 10)
  DEMO_WALLETS  unused in production (kept for local tooling)
  OWNERS        space-separated list of ALL owner nodes -> @@OWNER_RESOLVERS@@
"""
import os
import re
import sys


def opt(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def owner_p2p_port(node: str) -> int:
    m = re.fullmatch(r"owner(\d+)", node)
    return 9201 + 100 * (int(m.group(1)) - 1) if m else 9201


cb_host = opt("SWORNA_CB_HOST", "127.0.0.1")
owner_node = opt("OWNER_NODE", "owner")
bank_org = opt("BANK_ORG")
bank_msp = opt("BANK_MSP")
peer_port = opt("PEER_PORT")
owner_p2p = opt("OWNER_P2P")
bank_code = opt("BANK_CODE")
pool_size = int(opt("POOL_SIZE", "10"))
demo = [w for w in opt("DEMO_WALLETS").split(",") if w]
owners = [o for o in (opt("OWNERS") or opt("SWORNA_OWNERS")).split() if o]

resolvers = []
for node in owners:
    if node == owner_node:
        continue
    cert_found = False
    for candidate in [
        os.path.join("keys", node, "fsc", "msp", "signcerts", "cert.pem"),
        os.path.join(opt("SWORNA_TOKEN_SERVICES"), "keys", node, "fsc", "msp", "signcerts", "cert.pem"),
        os.path.join(os.path.dirname(__file__), "..", "token-services", "keys", node, "fsc", "msp", "signcerts", "cert.pem"),
    ]:
        # A resolvable-but-unreadable owner identity makes the FSC fail to
        # start, so only wire up owners whose signcert is really on disk.
        if not candidate:
            continue
        if candidate and os.path.exists(candidate):
            cert_found = True
            break
    if not cert_found:
        continue
    host = opt(f"SWORNA_OWNER_{node.upper()}_HOST", "127.0.0.1")
    resolvers.append(
        "      - name: %s\n"
        "        identity:\n"
        "          id: %s\n"
        "          path: /var/fsc/keys/%s/fsc/msp/signcerts/cert.pem\n"
        "        addresses:\n"
        "          P2P: %s:%d\n"
        "        aliases:\n"
        "          - %s" % (node, node, node, host, owner_p2p_port(node), node)
    )

wallets = []
for w in demo:
    wallets.append(
        "          - id: %s\n            path: /var/fsc/keys/%s/wallet/%s/msp\n            type: idemix" % (w, owner_node, w)
    )
if bank_code:
    for i in range(1, pool_size + 1):
        wid = "pool_%s_w%d" % (bank_code, i)
        is_default = "\n            default: true" if i == 1 else ""
        wallets.append(
            "          - id: %s%s\n            path: /var/fsc/keys/%s/wallet/%s/msp\n            type: idemix" % (wid, is_default, owner_node, wid)
        )

all_msps = []
cb_msp_candidates = [
    os.path.join("..", "network", "organizations", "peerOrganizations", "centralbank.sworna.example.com", "msp"),
    os.path.join(opt("SWORNA_NETWORK_HOME"), "organizations", "peerOrganizations", "centralbank.sworna.example.com", "msp"),
    os.path.join(os.path.dirname(__file__), "..", "network", "organizations", "peerOrganizations", "centralbank.sworna.example.com", "msp"),
]
if any(c and os.path.exists(c) for c in cb_msp_candidates):
    all_msps.append(
        "      - id: CentralBankMSP\n"
        "        mspType: bccsp\n"
        "        mspID: CentralBankMSP\n"
        "        path: /var/fsc/fabric/organizations/peerOrganizations/centralbank.sworna.example.com/msp"
    )

if bank_org and bank_msp:
    b_msp_candidates = [
        os.path.join("..", "network", "organizations", "peerOrganizations", f"{bank_org}.sworna.example.com", "msp"),
        os.path.join(opt("SWORNA_NETWORK_HOME"), "organizations", "peerOrganizations", f"{bank_org}.sworna.example.com", "msp"),
        os.path.join(os.path.dirname(__file__), "..", "network", "organizations", "peerOrganizations", f"{bank_org}.sworna.example.com", "msp"),
    ]
    if any(c and os.path.exists(c) for c in b_msp_candidates):
        entry = (
            f"      - id: {bank_msp}\n"
            f"        mspType: bccsp\n"
            f"        mspID: {bank_msp}\n"
            f"        path: /var/fsc/fabric/organizations/peerOrganizations/{bank_org}.sworna.example.com/msp"
        )
        if entry not in all_msps:
            all_msps.append(entry)

for node in owners:
    m = re.fullmatch(r"owner(\d+)", node)
    if m:
        k = m.group(1)
        # Only add bank MSP if it is actually usable on this host. An MSP dir
        # without cacerts makes the FSC refuse to start, so require the CA.
        msp_candidates = [
            os.path.join("..", "network", "organizations", "peerOrganizations", f"bank{k}.sworna.example.com", "msp"),
            os.path.join(opt("SWORNA_NETWORK_HOME"), "organizations", "peerOrganizations", f"bank{k}.sworna.example.com", "msp"),
            os.path.join(os.path.dirname(__file__), "..", "network", "organizations", "peerOrganizations", f"bank{k}.sworna.example.com", "msp"),
        ]
        usable = [
            c for c in msp_candidates
            if c and os.path.exists(os.path.join(c, "cacerts"))
        ]
        if usable:
            entry = (
                "      - id: Bank%sMSP\n"
                "        mspType: bccsp\n"
                "        mspID: Bank%sMSP\n"
                "        path: /var/fsc/fabric/organizations/peerOrganizations/bank%s.sworna.example.com/msp" % (k, k, k)
            )
            if entry not in all_msps:
                all_msps.append(entry)

# Trusted bank peers. The token chaincode's endorsement policy is a 3-org
# AND across CentralBankMSP + every Bank{k}MSP, so the issuer/auditor must
# trust each bank peer explicitly -- gossip discovery alone is not enough to
# satisfy the policy. A bank is only listed once it has actually been
# provisioned on this host (MSP dir present); otherwise the FSC refuses to
# start at all.
peer_entries = []
for node in owners:
    m = re.fullmatch(r"owner(\d+)", node)
    if not m:
        continue
    k = m.group(1)
    bank_org_name = f"bank{k}.sworna.example.com"
    org_base = os.path.join(
        os.path.dirname(__file__), "..", "network", "organizations",
        "peerOrganizations", bank_org_name,
    )
    tls_peer_cert = os.path.join(org_base, "peers", f"peer0.{bank_org_name}", "tls", "ca.crt")
    tls_ca_cert = os.path.join(org_base, "tlsca", f"tlsca.{bank_org_name}-cert.pem")
    if os.path.exists(tls_peer_cert):
        container_tls_cert = f"/var/fsc/fabric/organizations/peerOrganizations/{bank_org_name}/peers/peer0.{bank_org_name}/tls/ca.crt"
    elif os.path.exists(tls_ca_cert) and os.path.getsize(tls_ca_cert) > 0:
        container_tls_cert = f"/var/fsc/fabric/organizations/peerOrganizations/{bank_org_name}/tlsca/tlsca.{bank_org_name}-cert.pem"
    else:
        continue
    # Bank peers listen on their host-published port (9051 + 2000*(k-1)),
    # not the in-network 7051 -- the issuer/auditor run with network_mode host.
    p = 9051 + 2000 * (int(k) - 1)
    host = opt(f"SWORNA_OWNER_{node.upper()}_HOST", "127.0.0.1")
    peer_entries.append(
        "      - address: %s:%d\n"
        "        connectionTimeout: 10s\n"
        "        tlsEnabled: true\n"
        "        tlsRootCertFile: %s\n"
        "        serverNameOverride: peer0.%s" % (host, p, container_tls_cert, bank_org_name)
    )

with open(sys.argv[1]) as f:
    tpl = f.read()

listen_ip = "0.0.0.0"

out = tpl
out = out.replace("@@LISTEN_IP@@", listen_ip)
out = out.replace("@@CB_HOST@@", cb_host)
out = out.replace("@@OWNER_NODE@@", owner_node)
out = out.replace("@@OWNER_P2P@@", owner_p2p)
out = out.replace("@@BANK_ORG@@", bank_org)
out = out.replace("@@BANK_MSP@@", bank_msp)
out = out.replace("@@PEER_PORT@@", peer_port)
out = out.replace("@@OWNER_RESOLVERS@@", "\n".join(resolvers))
out = out.replace("@@WALLETS@@", "\n".join(wallets))
out = out.replace("@@ALL_MSPS@@", "\n".join(all_msps))
out = out.replace("@@PEERS@@", "\n".join(peer_entries))

sys.stdout.write(out)