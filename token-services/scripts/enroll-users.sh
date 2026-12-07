#!/usr/bin/env bash
# Wrapper delegating to the unified root scripts/enroll-users.sh so all
# token-CA enrollments share FABRIC_CA_CLIENT_HOME=token-services/keys/ca.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
exec "$ROOT/scripts/enroll-users.sh" "$@"