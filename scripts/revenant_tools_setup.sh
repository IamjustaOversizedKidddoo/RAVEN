#!/usr/bin/env bash
# Run as root in kali-linux. Finishes REVENANT attack-tool wiring + verifies.
set -u

echo "== httpx symlink (PD httpx-toolkit -> httpx) =="
ln -sf /usr/bin/httpx-toolkit /usr/local/bin/httpx
ls -l /usr/local/bin/httpx

echo "== jsluice (build if missing) =="
if ! command -v jsluice >/dev/null 2>&1; then
  export GOBIN=/usr/local/bin GOPATH=/root/go
  go install github.com/BishopFox/jsluice/cmd/jsluice@latest
fi

echo "== VERIFY (binary + version) =="
for t in subfinder httpx katana nuclei gowitness ffuf jsluice; do
  p="$(command -v "$t" 2>/dev/null || true)"
  if [ -n "$p" ]; then
    printf '  %-12s OK  %s\n' "$t" "$p"
  else
    printf '  %-12s MISSING\n' "$t"
  fi
done

echo "== root PATH sees them (wsl runner runs as -u root) =="
echo "PATH=$PATH"
