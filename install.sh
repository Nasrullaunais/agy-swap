#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${BIN_DIR:-${HOME}/.local/bin}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Warning: python3 was not found in PATH. Install Python 3.9 or newer before running agy-swap." >&2
fi

mkdir -p "${BIN_DIR}"
chmod 755 "${SCRIPT_DIR}/agy_swap.py"
ln -sf "${SCRIPT_DIR}/agy_swap.py" "${BIN_DIR}/agy-swap"

echo "Installed ${BIN_DIR}/agy-swap -> ${SCRIPT_DIR}/agy_swap.py"

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo ""
    echo "Note: ${BIN_DIR} is not in your PATH."
    if [ "$(uname -s)" = "Darwin" ]; then
      echo "Add this line to ~/.zshrc and restart your terminal:"
    else
      echo "Add this line to ~/.bashrc or ~/.zshrc and restart your terminal:"
    fi
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac
