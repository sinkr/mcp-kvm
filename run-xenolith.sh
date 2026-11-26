#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -z "${KVM_PASSWORD:-}" ]]; then
  if [[ "$(uname -s)" == "Darwin" ]]; then
    KVM_PASSWORD="$(security find-generic-password -s kvm-xenolith-password -a admin -w 2>/dev/null || true)"
  fi
  if [[ -z "${KVM_PASSWORD:-}" && -f "$HOME/.config/mcp-kvm/env" ]]; then
    # shellcheck disable=SC1091
    source "$HOME/.config/mcp-kvm/env"
  fi
fi
export KVM_PASSWORD
export MCP_KVM_ADAPTER="${MCP_KVM_ADAPTER:-pikvm}"
export KVM_HOST="${KVM_HOST:-kvm.xenolith.org}"
export KVM_USER="${KVM_USER:-admin}"
export KVM_VERIFY_SSL="${KVM_VERIFY_SSL:-true}"

if [[ -z "${SSL_CERT_FILE:-}" && -f "$HOME/src/mac-setup/files/xenolith-ca.crt" ]]; then
  export SSL_CERT_FILE="$HOME/src/mac-setup/files/xenolith-ca.crt"
fi

exec "$SCRIPT_DIR/.venv/bin/mcp-kvm-server" "$@"
