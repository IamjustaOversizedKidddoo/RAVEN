#!/usr/bin/env bash
# raven :: setup.sh
# Installs the full recon toolchain USER-LEVEL (no sudo) into the Kali home dir.
#   Go SDK        -> ~/.local/go        (GOROOT)
#   Go tools      -> ~/go/bin           (GOPATH/bin): subfinder httpx katana nuclei gowitness ffuf jsluice
#   waymore       -> pipx isolated venv (~/.local/bin/waymore)
# Idempotent: re-running skips what is already present. Safe to run again after a failure.
set -uo pipefail

LOG()  { echo "[$(date +%H:%M:%S)] $*"; }
WARN() { echo "[$(date +%H:%M:%S)] !! $*" >&2; }

export GOROOT="$HOME/.local/go"
export GOPATH="$HOME/go"
export GOBIN="$GOPATH/bin"
export PATH="$GOROOT/bin:$GOBIN:$HOME/.local/bin:$PATH"
mkdir -p "$HOME/.local" "$GOBIN" "$HOME/.config/raven"

FAILED=()

# ---------------------------------------------------------------- Go SDK
if command -v go >/dev/null 2>&1; then
  LOG "Go already present: $(go version)"
else
  LOG "Installing Go SDK (user-level) ..."
  GOVER="$(curl -fsSL 'https://go.dev/VERSION?m=text' 2>/dev/null | head -1)"
  [[ "$GOVER" == go* ]] || GOVER="go1.23.4"
  LOG "  version: $GOVER"
  TARBALL="/tmp/${GOVER}.linux-amd64.tar.gz"
  if curl -fL# -o "$TARBALL" "https://dl.google.com/go/${GOVER}.linux-amd64.tar.gz"; then
    rm -rf "$GOROOT"
    tar -C "$HOME/.local" -xzf "$TARBALL" && LOG "  Go installed: $("$GOROOT/bin/go" version)"
    rm -f "$TARBALL"
  else
    WARN "Go download failed"; FAILED+=("go")
  fi
fi

# ---------------------------------------------------------------- Go tools
if command -v go >/dev/null 2>&1; then
  export GOFLAGS="-buildvcs=false"
  install_go() { # name  module@ver
    local name="$1" mod="$2"
    if command -v "$name" >/dev/null 2>&1 && [[ -x "$GOBIN/$name" ]]; then
      LOG "  $name already installed"; return 0
    fi
    LOG "  go install $name ..."
    if go install "$mod" 2>&1 | sed 's/^/      /'; then
      [[ -x "$GOBIN/$name" ]] && LOG "  $name OK" || { WARN "$name: binary missing after install"; FAILED+=("$name"); }
    else
      WARN "$name: go install failed"; FAILED+=("$name")
    fi
  }
  LOG "Installing Go recon tools ..."
  install_go subfinder "github.com/projectdiscovery/subfinder/v2/cmd/subfinder@latest"
  install_go httpx     "github.com/projectdiscovery/httpx/cmd/httpx@latest"
  install_go katana    "github.com/projectdiscovery/katana/cmd/katana@latest"
  install_go nuclei    "github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest"
  install_go gowitness "github.com/sensepost/gowitness@latest"
  install_go ffuf      "github.com/ffuf/ffuf/v2@latest"
  install_go jsluice   "github.com/BishopFox/jsluice/cmd/jsluice@latest"
else
  WARN "Skipping Go tools (no go)"
fi

# ---------------------------------------------------------------- waymore (pipx)
LOG "Installing waymore (pipx) ..."
if ! command -v pipx >/dev/null 2>&1; then
  pip3 install --user --break-system-packages -q pipx 2>/dev/null \
    || pip3 install --user -q pipx 2>/dev/null \
    || WARN "pipx install via pip failed"
fi
export PATH="$HOME/.local/bin:$PATH"
if command -v pipx >/dev/null 2>&1; then
  if command -v waymore >/dev/null 2>&1; then
    LOG "  waymore already installed"
  else
    pipx install waymore 2>&1 | sed 's/^/      /' || { WARN "waymore install failed"; FAILED+=("waymore"); }
  fi
else
  WARN "pipx unavailable -> waymore not installed"; FAILED+=("waymore")
fi

# ---------------------------------------------------------------- nuclei templates
if command -v nuclei >/dev/null 2>&1; then
  LOG "Updating nuclei templates (first run) ..."
  nuclei -update-templates -silent 2>&1 | tail -3 | sed 's/^/      /' || true
fi

# ---------------------------------------------------------------- persist PATH
ENVF="$HOME/.config/raven/env.sh"
cat > "$ENVF" <<'EOF'
# raven environment (sourced by orchestrator and shells)
export GOROOT="$HOME/.local/go"
export GOPATH="$HOME/go"
export PATH="$GOROOT/bin:$GOPATH/bin:$HOME/.local/bin:$PATH"
EOF
if ! grep -q 'raven/env.sh' "$HOME/.bashrc" 2>/dev/null; then
  printf '\n# raven toolchain\n[ -f "$HOME/.config/raven/env.sh" ] && source "$HOME/.config/raven/env.sh"\n' >> "$HOME/.bashrc"
  LOG "Added env source to ~/.bashrc"
fi

# ---------------------------------------------------------------- summary
echo
LOG "=================== INSTALL SUMMARY ==================="
for t in subfinder httpx gowitness waymore katana jsluice ffuf nuclei; do
  if command -v "$t" >/dev/null 2>&1; then
    echo "  [ OK ] $t  -> $(command -v "$t")"
  else
    echo "  [MISS] $t"
  fi
done
echo "  chromium (gowitness): $(command -v chromium 2>/dev/null || echo 'not found')"
if ((${#FAILED[@]})); then
  echo
  WARN "Failed/incomplete: ${FAILED[*]}"
  echo "RAVEN_SETUP_RESULT=PARTIAL"
else
  echo
  LOG "All tools installed."
  echo "RAVEN_SETUP_RESULT=OK"
fi
