#!/usr/bin/env bash
# =============================================================================
#  raven  ::  "build our own hacker"
#  An ordered recon + active-scan pipeline. Steps run in THIS fixed order:
#    1 subfinder  2 httpx  3 nmap  4 gobuster  5 wpscan  6 gowitness
#    7 waymore  8 katana  9 jsluice  10 ffuf  11 nuclei  12 burp(handoff)  13 claude(digest)
#  Step 13 (analysis) is done by Claude reading the digest + raw loot.
#
#  USE ONLY against targets you are authorized to test.
# =============================================================================
set -uo pipefail

# ---- load toolchain PATH (go/bin, pipx) for non-login shells ----------------
[ -f "$HOME/.config/raven/env.sh" ] && source "$HOME/.config/raven/env.sh"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STEPS=(subfinder httpx nmap gobuster wpscan gowitness waymore katana jsluice ffuf nuclei burp digest)

# ------------------------------------------------------------------ defaults
TARGET=""; SINGLE=0; OUT_ROOT="$SCRIPT_DIR/loot"
FROM=""; SKIP=""; ONLY=""; RESUME=0; YES=0
THREADS=40; DEPTH=3; MAXJS=150; MAXFFUF=15; RPS=0; PAR=4; FAST=1
WORDLIST=""; SEED_SUBS=""
BURP_URL="${BURP_API_URL:-}"; BURP_KEY="${BURP_API_KEY:-}"

C_R=$'\e[0m'; C_B=$'\e[1m'; C_G=$'\e[32m'; C_Y=$'\e[33m'; C_C=$'\e[36m'; C_M=$'\e[35m'; C_RED=$'\e[31m'
log()  { echo "${C_C}[$(date +%H:%M:%S)]${C_R} $*"; }
step() { echo; echo "${C_M}${C_B}==[ $* ]==${C_R}"; }
ok()   { echo "   ${C_G}OK${C_R}  $*"; }
warn() { echo "   ${C_Y}!!${C_R}  $*" >&2; }
die()  { echo "${C_RED}FATAL:${C_R} $*" >&2; exit 1; }

usage() {
cat <<EOF
${C_B}raven${C_R} — ordered recon pipeline

  bash raven.sh [options] <target-domain|url>

Target:
  example.com                 apex domain (full chain incl. subdomain enum)
  https://app.example.com     a URL/host  (use with --single)

Options:
  --single            treat target as one host/URL (skip subfinder; seed live list)
  --from STEP         start at STEP, reusing the latest run dir (implies --resume)
  --only  LIST        run ONLY these steps (comma list)
  --skip  LIST        skip these steps (comma list)
  --resume            reuse the latest run dir instead of a new timestamp
  --out DIR           output root (default: $OUT_ROOT)
  --seed-subs FILE    extra known subdomains to feed httpx
  --wordlist FILE     ffuf wordlist (default: seclists/dirb if found, else bundled)
  --threads N         concurrency (default $THREADS)
  --depth N           katana crawl depth (default $DEPTH)
  --max-js N          cap JS files fetched for jsluice (default $MAXJS)
  --max-ffuf-hosts N  cap hosts fuzzed by ffuf/gobuster/wpscan (default $MAXFFUF)
  --parallel N        hosts scanned at once in ffuf/gobuster/wpscan (default $PAR)
  --thorough          add slow extras: screenshots + web-archive + full crawl depth
                      (default is FAST — those are skipped so the full scan is quick)
  --rps N             rate limit for httpx/nuclei (0 = unlimited)
  --burp-url URL      Burp REST API base (e.g. http://127.0.0.1:1337) -> pushes scan
  --burp-key KEY      Burp REST API key
  --yes               skip the authorization confirmation prompt
  -h|--help           this help

STEPS (fixed order): ${STEPS[*]}
EOF
}

# ------------------------------------------------------------------ args
while [[ $# -gt 0 ]]; do
  case "$1" in
    --single) SINGLE=1;;
    --from) FROM="$2"; RESUME=1; shift;;
    --only) ONLY="$2"; shift;;
    --skip) SKIP="$2"; shift;;
    --resume) RESUME=1;;
    --out) OUT_ROOT="$2"; shift;;
    --seed-subs) SEED_SUBS="$2"; shift;;
    --wordlist) WORDLIST="$2"; shift;;
    --threads) THREADS="$2"; shift;;
    --depth) DEPTH="$2"; shift;;
    --max-js) MAXJS="$2"; shift;;
    --max-ffuf-hosts) MAXFFUF="$2"; shift;;
    --parallel) PAR="$2"; shift;;
    --thorough|--slow) FAST=0;;
    --fast) FAST=1;;
    --rps) RPS="$2"; shift;;
    --burp-url) BURP_URL="$2"; shift;;
    --burp-key) BURP_KEY="$2"; shift;;
    --yes|-y) YES=1;;
    -h|--help) usage; exit 0;;
    -*) die "unknown option: $1 (see --help)";;
    *) TARGET="$1";;
  esac
  shift
done
[[ -n "$TARGET" ]] || { usage; die "no target given"; }

# normalize target -> DOMAIN (apex/host, no scheme) and TARGET_URL
TARGET_URL="$TARGET"
DOMAIN="$(echo "$TARGET" | sed -E 's#^[a-zA-Z]+://##; s#/.*$##; s#:.*$##')"
HOSTPORT="$(echo "$TARGET" | sed -E 's#^[a-zA-Z]+://##; s#/.*$##')"   # keeps :port for single-host probing
[[ "$TARGET" == *"://"* ]] || TARGET_URL="https://$TARGET"
[[ "$TARGET" == *"://"* ]] && SINGLE=1   # a full URL is inherently single-host

# ------------------------------------------------------------------ step selection
in_csv() { local n="$1" csv="$2"; [[ ",$csv," == *",$n,"* ]]; }
declare -A DO
for s in "${STEPS[@]}"; do DO[$s]=1; done
if [[ -n "$ONLY" ]]; then for s in "${STEPS[@]}"; do DO[$s]=0; done; for s in "${STEPS[@]}"; do in_csv "$s" "$ONLY" && DO[$s]=1; done; fi
if [[ -n "$SKIP" ]]; then for s in "${STEPS[@]}"; do in_csv "$s" "$SKIP" && DO[$s]=0; done; fi
if [[ -n "$FROM" ]]; then
  local_hit=0
  for s in "${STEPS[@]}"; do
    [[ "$s" == "$FROM" ]] && local_hit=1
    [[ $local_hit -eq 0 ]] && DO[$s]=0
  done
  [[ $local_hit -eq 1 ]] || die "--from: unknown step '$FROM'"
fi
[[ $SINGLE -eq 1 ]] && DO[subfinder]=0
# FAST mode (default): drop the slow non-scan extras and shallow the crawl so a FULL
# scan still finishes quickly; --thorough restores screenshots + web-archive + depth.
if [[ $FAST -eq 1 && -z "$ONLY" ]]; then
  DO[gowitness]=0; DO[waymore]=0
  [[ $DEPTH -gt 2 ]] && DEPTH=2
fi

want() { [[ "${DO[$1]}" == "1" ]]; }

# ------------------------------------------------------------------ run dir
mkdir -p "$OUT_ROOT/$DOMAIN"
LATEST_PTR="$OUT_ROOT/$DOMAIN/LATEST"
if [[ $RESUME -eq 1 && -f "$LATEST_PTR" ]]; then
  RUN="$(cat "$LATEST_PTR")"
  [[ -d "$RUN" ]] || RESUME=0
fi
if [[ $RESUME -ne 1 || -z "${RUN:-}" ]]; then
  RUN="$OUT_ROOT/$DOMAIN/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$RUN"
  echo "$RUN" > "$LATEST_PTR"
fi
mkdir -p "$RUN"/{screenshots,jsfiles,ffuf,nmap,gobuster,wpscan}

# files
F_SUBS="$RUN/subs.txt"
F_HTTPX="$RUN/httpx.jsonl"
F_LIVE="$RUN/live.txt"
F_WAYMORE="$RUN/waymore-urls.txt"
F_KATANA="$RUN/katana-urls.txt"
F_JSURLS="$RUN/jsurls.txt"
F_JSLUICE_U="$RUN/jsluice-urls.jsonl"
F_JSLUICE_S="$RUN/jsluice-secrets.jsonl"
F_NUCLEI="$RUN/nuclei.jsonl"
F_NMAP="$RUN/nmap.txt"
F_ALLURLS="$RUN/all-urls.txt"
F_SCOPE="$RUN/burp-scope.txt"
SUMMARY="$RUN/SUMMARY.txt"
[[ $RESUME -eq 1 && -f "$SUMMARY" ]] || : > "$SUMMARY"   # keep tallies across --resume/--only runs
record() { echo "$1" | tee -a "$SUMMARY" >/dev/null; }
# bounded parallelism: block until fewer than $PAR background jobs are running
throttle() { while [[ "$(jobs -rp | wc -l)" -ge "${PAR:-4}" ]]; do wait -n 2>/dev/null || sleep 0.3; done; }
# per-host thread budget so $PAR concurrent scans don't blow past $THREADS total load
PT=$(( THREADS / (PAR>0?PAR:1) )); (( PT < 8 )) && PT=8

have() { command -v "$1" >/dev/null 2>&1; }
# JSON line field extractor (no jq dependency)
jfield() { python3 -I -c '
import sys,json
fld=sys.argv[2]
try: fh=open(sys.argv[1])
except FileNotFoundError: sys.exit(0)
for ln in fh:
    ln=ln.strip()
    if not ln: continue
    try: o=json.loads(ln)
    except Exception: continue
    v=o.get(fld)
    if v: print(v)
' "$1" "$2"; }

RL_HTTPX=(); RL_NUCLEI=()
[[ "$RPS" != "0" ]] && { RL_HTTPX=(-rate-limit "$RPS"); RL_NUCLEI=(-rate-limit "$RPS"); }

# ------------------------------------------------------------------ banner + authz gate
clear 2>/dev/null || true
cat <<EOF
${C_M}${C_B}
   >>  R A V E N  <<   recon & breach pipeline
${C_R}   target domain : ${C_B}$DOMAIN${C_R}
   target url    : $TARGET_URL
   mode          : $([[ $SINGLE -eq 1 ]] && echo 'single-host' || echo 'full (subdomain enum)')  ·  $([[ $FAST -eq 1 ]] && echo "FAST (parallel x$PAR)" || echo 'thorough')
   run dir       : $RUN
   steps         : $(for s in "${STEPS[@]}"; do want "$s" && printf '%s ' "$s"; done)
EOF
echo "${C_Y}   >> Only run this against systems you are authorized to test. <<${C_R}"
if [[ $YES -ne 1 ]]; then
  if [[ -t 0 ]]; then
    read -r -p "   Type the target domain to confirm authorization: " CONFIRM
    [[ "$CONFIRM" == "$DOMAIN" ]] || die "confirmation mismatch — aborting"
  else
    die "non-interactive run requires --yes (authorization acknowledgement)"
  fi
fi

# ============================================================ STEP 1: subfinder
if want subfinder; then
  step "1/13 subfinder — passive subdomain enumeration"
  if have subfinder; then
    subfinder -d "$DOMAIN" -all -silent 2>/dev/null | sort -u > "$F_SUBS"
    echo "$DOMAIN" >> "$F_SUBS"
    [[ -n "$SEED_SUBS" && -f "$SEED_SUBS" ]] && cat "$SEED_SUBS" >> "$F_SUBS"
    sort -u -o "$F_SUBS" "$F_SUBS"
    record "subfinder: $(wc -l < "$F_SUBS") subdomains"
    ok "$(wc -l < "$F_SUBS") subdomains -> $F_SUBS"
  else warn "subfinder missing — skipped"; fi
fi
# ensure an input list exists for httpx even in single mode
if [[ ! -s "$F_SUBS" ]]; then
  { [[ $SINGLE -eq 1 ]] && echo "$HOSTPORT" || echo "$DOMAIN"; } > "$F_SUBS"
  [[ -n "$SEED_SUBS" && -f "$SEED_SUBS" ]] && cat "$SEED_SUBS" >> "$F_SUBS" && sort -u -o "$F_SUBS" "$F_SUBS"
fi

# ============================================================ STEP 2: httpx
if want httpx; then
  step "2/13 httpx — probing for live web hosts"
  if have httpx; then
    httpx -l "$F_SUBS" -silent -json -sc -title -td -ip -location -server \
          -threads "$THREADS" "${RL_HTTPX[@]}" -o "$F_HTTPX" 2>/dev/null
    jfield "$F_HTTPX" url | sort -u > "$F_LIVE"
    # single URL target: make sure it's in the live list
    [[ $SINGLE -eq 1 ]] && { echo "$TARGET_URL" >> "$F_LIVE"; sort -u -o "$F_LIVE" "$F_LIVE"; }
    record "httpx: $(wc -l < "$F_LIVE") live hosts"
    ok "$(wc -l < "$F_LIVE") live hosts -> $F_LIVE"
  else
    warn "httpx missing — seeding live list from target"
    { [[ $SINGLE -eq 1 ]] && echo "$TARGET_URL" || sed 's#^#https://#' "$F_SUBS"; } | sort -u > "$F_LIVE"
  fi
fi
[[ -s "$F_LIVE" ]] || { [[ $SINGLE -eq 1 ]] && echo "$TARGET_URL" > "$F_LIVE" || sed 's#^#https://#' "$F_SUBS" | sort -u > "$F_LIVE"; }

# ============================================================ STEP 3: nmap
if want nmap; then
  step "3/13 nmap — port & service scan (unprivileged -sT)"
  if have nmap; then
    # curated high-value port set (fast; covers web/admin/db/cache + WebLogic 7001)
    NMAP_PORTS="21,22,23,25,53,80,81,110,135,139,143,443,445,993,995,1433,1521,2049,3000,3306,3389,4280,5432,5601,5900,6379,7001,8000,8080,8081,8443,9000,9200,9300,11211,27017"
    # unique hostnames from the live list (+ apex); nmap resolves them itself
    sed -E 's#^[a-zA-Z]+://##; s#[:/].*$##' "$F_LIVE" 2>/dev/null | sort -u > "$RUN/nmap/targets.txt"
    echo "$DOMAIN" >> "$RUN/nmap/targets.txt"; sort -u -o "$RUN/nmap/targets.txt" "$RUN/nmap/targets.txt"
    nt=$(wc -l < "$RUN/nmap/targets.txt")
    log "   scanning $nt host(s) across $(echo "$NMAP_PORTS" | tr ',' '\n' | wc -l) high-value ports, service/version detection"
    # -sT connect scan + -Pn skip ping (both work without root); -sV --version-light for speed
    nmap -iL "$RUN/nmap/targets.txt" -sT -sV --version-light -Pn -T4 -p "$NMAP_PORTS" --open \
         -oN "$F_NMAP" -oX "$RUN/nmap/nmap.xml" >/dev/null 2>&1 || warn "nmap returned errors (continuing)"
    nopen=$(grep -cE '^[0-9]+/tcp +open' "$F_NMAP" 2>/dev/null); nopen=${nopen:-0}
    record "nmap: $nopen open service line(s) across $nt host(s) -> nmap.txt"
    ok "$nopen open services -> $F_NMAP"
  else warn "nmap missing — skipped"; : > "$F_NMAP"; fi
fi

# ============================================================ STEP 4: gobuster
if want gobuster; then
  step "4/13 gobuster — directory brute force"
  if have gobuster; then
    if [[ -z "$WORDLIST" ]]; then
      for w in \
        /usr/share/seclists/Discovery/Web-Content/raft-small-words.txt \
        /usr/share/seclists/Discovery/Web-Content/common.txt \
        /usr/share/wordlists/dirb/common.txt \
        "$SCRIPT_DIR/wordlists/common.txt"; do
        [[ -f "$w" ]] && { WORDLIST="$w"; break; }
      done
    fi
    if [[ -f "$WORDLIST" ]]; then
      log "   wordlist: $WORDLIST  ($(wc -l < "$WORDLIST") entries)"
      i=0
      while read -r host; do
        [[ -z "$host" ]] && continue
        i=$((i+1)); [[ $i -gt $MAXFFUF ]] && { warn "gobuster host cap ($MAXFFUF) reached"; break; }
        throttle
        ( safe=$(printf '%s' "$host" | sed -E 's#[^a-zA-Z0-9]+#_#g')
          gobuster dir -u "${host%/}" -w "$WORDLIST" -q -k -t "$PT" \
                   -o "$RUN/gobuster/$safe.txt" >/dev/null 2>&1 || true ) &
      done < "$F_LIVE"
      wait
      ghits=$(cat "$RUN"/gobuster/*.txt 2>/dev/null | grep -cE '\(Status: [0-9]+\)'); ghits=${ghits:-0}
      record "gobuster: $ghits path(s) across $((i<MAXFFUF?i:MAXFFUF)) host(s) -> gobuster/"
      ok "$ghits paths -> $RUN/gobuster/"
    else warn "no wordlist found — gobuster skipped"; fi
  else warn "gobuster missing — skipped"; fi
fi

# ============================================================ STEP 5: wpscan
if want wpscan; then
  step "5/13 wpscan — WordPress enumeration"
  if have wpscan; then
    i=0
    while read -r host; do
      [[ -z "$host" ]] && continue
      i=$((i+1)); [[ $i -gt $MAXFFUF ]] && { warn "wpscan host cap ($MAXFFUF) reached"; break; }
      throttle
      ( safe=$(printf '%s' "$host" | sed -E 's#[^a-zA-Z0-9]+#_#g')
        # wpscan self-detects WordPress and exits fast on non-WP hosts
        wpscan --url "$host" --no-banner --disable-tls-checks --random-user-agent \
               --format json -o "$RUN/wpscan/$safe.json" \
               ${WPSCAN_API_TOKEN:+--api-token "$WPSCAN_API_TOKEN"} >/dev/null 2>&1 || true ) &
    done < "$F_LIVE"
    wait
    wpf=$(find "$RUN/wpscan" -name '*.json' -size +2c 2>/dev/null | wc -l)
    record "wpscan: scanned $((i<MAXFFUF?i:MAXFFUF)) host(s), $wpf WordPress result file(s) -> wpscan/"
    ok "$wpf WordPress result file(s) -> $RUN/wpscan/"
  else warn "wpscan missing — skipped (install:  sudo apt install wpscan   or   gem install wpscan)"; fi
fi

# ============================================================ STEP 6: gowitness
if want gowitness; then
  step "6/13 gowitness — screenshotting live hosts"
  if have gowitness; then
    CHROME="$(command -v chromium || command -v chromium-browser || command -v google-chrome || true)"
    CH=(); [[ -n "$CHROME" ]] && CH=(--chrome-path "$CHROME")
    # v3 (cobra) syntax; fall back to legacy v2 positional form
    if gowitness scan file -f "$F_LIVE" --screenshot-path "$RUN/screenshots" \
         "${CH[@]}" --timeout 25 >/dev/null 2>&1; then :;
    elif gowitness file -f "$F_LIVE" -P "$RUN/screenshots" >/dev/null 2>&1; then :;
    else warn "gowitness run had errors (continuing)"; fi
    n=$(find "$RUN/screenshots" -type f \( -name '*.png' -o -name '*.jpeg' -o -name '*.jpg' \) 2>/dev/null | wc -l)
    record "gowitness: $n screenshots"
    ok "$n screenshots -> $RUN/screenshots"
  else warn "gowitness missing — skipped"; fi
fi

# ============================================================ STEP 7: waymore
if want waymore; then
  step "7/13 waymore — historical URLs from web archives"
  if have waymore; then
    waymore -i "$DOMAIN" -mode U -oU "$F_WAYMORE" >/dev/null 2>&1 || warn "waymore returned errors (continuing)"
    [[ -f "$F_WAYMORE" ]] && sort -u -o "$F_WAYMORE" "$F_WAYMORE" || : > "$F_WAYMORE"
    record "waymore: $(wc -l < "$F_WAYMORE") archived URLs"
    ok "$(wc -l < "$F_WAYMORE") URLs -> $F_WAYMORE"
  else warn "waymore missing — skipped"; : > "$F_WAYMORE"; fi
fi

# ============================================================ STEP 8: katana
if want katana; then
  step "8/13 katana — active crawl of live hosts"
  if have katana; then
    katana -list "$F_LIVE" -d "$DEPTH" -jc -kf all -fs fqdn -c "$THREADS" -silent \
           -o "$F_KATANA" 2>/dev/null || warn "katana returned errors (continuing)"
    [[ -f "$F_KATANA" ]] && sort -u -o "$F_KATANA" "$F_KATANA" || : > "$F_KATANA"
    record "katana: $(wc -l < "$F_KATANA") crawled URLs"
    ok "$(wc -l < "$F_KATANA") URLs -> $F_KATANA"
  else warn "katana missing — skipped"; : > "$F_KATANA"; fi
fi

# ============================================================ STEP 9: jsluice
if want jsluice; then
  step "9/13 jsluice — URLs & secrets from JavaScript"
  # gather + fetch JS files (independent of which extractor we use)
  cat "$F_KATANA" "$F_WAYMORE" "$F_LIVE" 2>/dev/null \
    | grep -iE '\.js($|\?)' | sort -u > "$F_JSURLS" || true
  n=$(wc -l < "$F_JSURLS" 2>/dev/null || echo 0)
  log "   fetching up to $MAXJS of $n JS files"
  i=0
  while read -r u; do
    [[ -z "$u" ]] && continue
    i=$((i+1)); [[ $i -gt $MAXJS ]] && break
    fn=$(printf '%s' "$u" | md5sum | cut -c1-16)
    curl -skL --max-time 15 "$u" -o "$RUN/jsfiles/$fn.js" 2>/dev/null || true
  done < "$F_JSURLS"
  : > "$F_JSLUICE_U"; : > "$F_JSLUICE_S"
  if ls "$RUN"/jsfiles/*.js >/dev/null 2>&1; then
    if have jsluice; then
      cat "$RUN"/jsfiles/*.js | jsluice urls    > "$F_JSLUICE_U" 2>/dev/null || true
      cat "$RUN"/jsfiles/*.js | jsluice secrets > "$F_JSLUICE_S" 2>/dev/null || true
    elif have python3 && [[ -f "$SCRIPT_DIR/lib/jsfallback.py" ]]; then
      warn "jsluice missing — using built-in JS extractor (install gcc + rerun setup.sh for full jsluice)"
      python3 -I "$SCRIPT_DIR/lib/jsfallback.py" "$RUN/jsfiles" "$F_JSLUICE_U" "$F_JSLUICE_S" 2>/dev/null || true
    else
      warn "no jsluice and no python fallback — step 6 produced nothing"
    fi
  else
    warn "no JS files fetched (target may have no external JS)"
  fi
  record "jsluice: $(wc -l < "$F_JSLUICE_U" 2>/dev/null||echo 0) urls, $(wc -l < "$F_JSLUICE_S" 2>/dev/null||echo 0) secret candidates"
  ok "secrets -> $F_JSLUICE_S"
fi

# ============================================================ STEP 10: ffuf
if want ffuf; then
  step "10/13 ffuf — content discovery"
  if have ffuf; then
    if [[ -z "$WORDLIST" ]]; then
      for w in \
        /usr/share/seclists/Discovery/Web-Content/raft-small-words.txt \
        /usr/share/seclists/Discovery/Web-Content/common.txt \
        /usr/share/wordlists/dirb/common.txt \
        "$SCRIPT_DIR/wordlists/common.txt"; do
        [[ -f "$w" ]] && { WORDLIST="$w"; break; }
      done
    fi
    [[ -f "$WORDLIST" ]] || warn "no wordlist found — ffuf skipped"
    if [[ -f "$WORDLIST" ]]; then
      log "   wordlist: $WORDLIST  ($(wc -l < "$WORDLIST") entries)"
      i=0
      while read -r host; do
        [[ -z "$host" ]] && continue
        i=$((i+1)); [[ $i -gt $MAXFFUF ]] && { warn "ffuf host cap ($MAXFFUF) reached"; break; }
        throttle
        ( safe=$(printf '%s' "$host" | sed -E 's#[^a-zA-Z0-9]+#_#g')
          ffuf -u "${host%/}/FUZZ" -w "$WORDLIST" -ac -t "$PT" \
               -mc 200,204,301,302,307,401,403,405 \
               -of json -o "$RUN/ffuf/$safe.json" -s 2>/dev/null || true ) &
      done < "$F_LIVE"
      wait
      hits=$(cat "$RUN"/ffuf/*.json 2>/dev/null | jfield /dev/stdin results 2>/dev/null | wc -l)
      record "ffuf: fuzzed $((i<MAXFFUF?i:MAXFFUF)) host(s) -> $RUN/ffuf/"
      ok "results -> $RUN/ffuf/"
    fi
  else warn "ffuf missing — skipped"; fi
fi

# ============================================================ STEP 11: nuclei
if want nuclei; then
  step "11/13 nuclei — vulnerability templates"
  if have nuclei; then
    NUC_SEV="info,low,medium,high,critical"; [[ $FAST -eq 1 ]] && NUC_SEV="medium,high,critical"
    nuclei -l "$F_LIVE" -jsonl -o "$F_NUCLEI" -silent "${RL_NUCLEI[@]}" -c 50 \
           -severity "$NUC_SEV" 2>/dev/null || warn "nuclei returned errors (continuing)"
    [[ -f "$F_NUCLEI" ]] || : > "$F_NUCLEI"
    crit=$(grep -c '"severity":"critical"' "$F_NUCLEI" 2>/dev/null); crit=${crit:-0}
    high=$(grep -c '"severity":"high"'     "$F_NUCLEI" 2>/dev/null); high=${high:-0}
    med=$(grep -c  '"severity":"medium"'   "$F_NUCLEI" 2>/dev/null); med=${med:-0}
    tot=$(wc -l < "$F_NUCLEI" 2>/dev/null); tot=${tot:-0}
    record "nuclei: $tot findings (crit:$crit high:$high med:$med)"
    ok "$tot findings -> $F_NUCLEI"
  else warn "nuclei missing — skipped"; : > "$F_NUCLEI"; fi
fi

# ============================================================ STEP 12: burp (handoff)
if want burp; then
  step "12/13 burp — handoff for manual testing"
  # aggregate every URL/host we found
  { cat "$F_LIVE" "$F_KATANA" "$F_WAYMORE" 2>/dev/null
    jfield "$F_JSLUICE_U" url 2>/dev/null
    for f in "$RUN"/ffuf/*.json; do [[ -f "$f" ]] && python3 -I -c '
import sys,json
try: d=json.load(open(sys.argv[1]))
except Exception: sys.exit(0)
for r in d.get("results",[]):
    u=r.get("url");  print(u) if u else None' "$f"; done
  } 2>/dev/null | grep -E '^https?://' | sort -u > "$F_ALLURLS"
  # scope = apex + discovered hosts
  { echo "$DOMAIN"; sed -E 's#^https?://##; s#[:/].*$##' "$F_ALLURLS"; cat "$F_SUBS" 2>/dev/null; } \
    | sort -u | grep -E "(^|\.)$(printf '%s' "$DOMAIN" | sed 's/\./\\./g')$|^$DOMAIN$" > "$F_SCOPE" || cp "$F_SUBS" "$F_SCOPE"
  record "burp: $(wc -l < "$F_ALLURLS") urls, $(wc -l < "$F_SCOPE") in-scope hosts"
  cat > "$RUN/BURP-HANDOFF.md" <<EOF
# Burp Suite handoff — $DOMAIN

Recon produced **$(wc -l < "$F_ALLURLS") URLs** across **$(wc -l < "$F_SCOPE") in-scope hosts**.

## Load into Burp (Community or Pro)
1. Target > Scope > Use advanced scope control. Add each host from \`burp-scope.txt\`
   (or add a regex for \`^https?://([a-z0-9.-]+\.)?${DOMAIN//./\\.}\`).
2. Feed the URL list through the proxy to populate the site map:
   \`\`\`bash
   # route every discovered URL through Burp's proxy (default 127.0.0.1:8080)
   while read u; do curl -sk -x http://127.0.0.1:8080 -o /dev/null "\$u"; done < all-urls.txt
   \`\`\`
3. Right-click the target host in the site map > *Actively scan* (Pro) or test by hand (Community).

## Priorities (from recon)
- nuclei findings: see \`nuclei.jsonl\`  (triage crit/high first)
- ffuf hits:        see \`ffuf/*.json\`   (hidden dirs/files, 401/403 worth probing)
- jsluice secrets:  see \`jsluice-secrets.jsonl\` (API keys/tokens/endpoints in JS)

## Files
- all-urls.txt       — every URL (proxy-feed list above)
- burp-scope.txt     — in-scope hosts
EOF
  ok "handoff -> $RUN/BURP-HANDOFF.md  (all-urls.txt, burp-scope.txt)"

  # optional: push to Burp REST API (Pro) if configured
  if [[ -n "$BURP_URL" ]]; then
    log "   pushing scan to Burp REST API at $BURP_URL"
    SEEDS=$(python3 -I -c '
import sys,json
urls=[l.strip() for l in open(sys.argv[1]) if l.strip()][:200]
print(json.dumps(urls))' "$F_ALLURLS")
    KEYPART=""; [[ -n "$BURP_KEY" ]] && KEYPART="/$BURP_KEY"
    code=$(curl -s -o "$RUN/burp-scan-response.json" -w '%{http_code}' \
      -X POST "${BURP_URL%/}${KEYPART}/v0.1/scan" \
      -H 'Content-Type: application/json' \
      --data "{\"urls\": $SEEDS}" 2>/dev/null || echo "000")
    [[ "$code" =~ ^2 ]] && ok "Burp scan queued (HTTP $code)" || warn "Burp REST push failed (HTTP $code) — handoff files still written"
  else
    log "   (no --burp-url given; wrote handoff files for manual import)"
  fi
fi

# ============================================================ STEP 13: claude digest
if want digest; then
  step "13/13 claude — building analysis digest"
  DIGEST="$RUN/digest.md"
  topnuclei=$(python3 -I -c '
import sys,json
order={"critical":0,"high":1,"medium":2,"low":3,"info":4}
rows=[]
try: fh=open(sys.argv[1])
except FileNotFoundError: sys.exit(0)
for ln in fh:
    try: o=json.loads(ln)
    except Exception: continue
    inf=o.get("info",{}) or {}
    rows.append((order.get(inf.get("severity","info"),5),
                 inf.get("severity","info"), o.get("template-id",""),
                 o.get("matched-at", o.get("host",""))))
rows.sort()
for _,sev,tid,at in rows[:40]:
    print(f"- **{sev}** `{tid}` — {at}")
' "$F_NUCLEI")
  secrets=$(python3 -I -c '
import sys,json
try: fh=open(sys.argv[1])
except FileNotFoundError: sys.exit(0)
n=0
for ln in fh:
    try: o=json.loads(ln)
    except Exception: continue
    k=o.get("kind",""); sev=o.get("severity","")
    data=o.get("data",{})
    print(f"- {k} ({sev}) {str(data)[:160]}"); n+=1
    if n>=30: break
' "$F_JSLUICE_S")

  {
    echo "# Recon digest — $DOMAIN"
    echo
    echo "- run: \`$RUN\`"
    echo "- generated: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo
    echo "## Pipeline tallies"
    echo '```'
    cat "$SUMMARY"
    echo '```'
    echo
    echo "## Live hosts (httpx: status / title / tech)"
    python3 -I -c '
import sys,json
try: fh=open(sys.argv[1])
except FileNotFoundError: sys.exit(0)
for ln in fh:
    try: o=json.loads(ln)
    except Exception: continue
    u=o.get("url",""); sc=o.get("status_code",""); ti=o.get("title",""); tech=",".join(o.get("tech",[]) or [])
    print("- %s  [%s] %r  %s" % (u,sc,ti,tech))
' "$F_HTTPX" | head -60
    echo
    echo "## Top nuclei findings (severity-ordered, max 40)"
    [[ -n "$topnuclei" ]] && echo "$topnuclei" || echo "_none_"
    echo
    echo "## jsluice secret candidates (max 30 — VERIFY, many are false positives)"
    [[ -n "$secrets" ]] && echo "$secrets" || echo "_none_"
    echo
    echo "## ffuf hits"
    for f in "$RUN"/ffuf/*.json; do
      [[ -f "$f" ]] || continue
      python3 -I -c '
import sys,json,os
try: d=json.load(open(sys.argv[1]))
except Exception: sys.exit(0)
rs=d.get("results",[])
if rs: print(f"### {os.path.basename(sys.argv[1])}")
for r in rs[:40]:
    print(f"- [{r.get(\"status\")}] {r.get(\"url\")}  ({r.get(\"length\")}b)")' "$f"
    done
    echo
    echo "## nmap — open ports & services"
    echo '```'
    grep -E '(Nmap scan report for|^[0-9]+/tcp +open)' "$F_NMAP" 2>/dev/null | head -150
    [[ -s "$F_NMAP" ]] || echo "_none_"
    echo '```'
    echo
    echo "## gobuster — discovered paths"
    gb_any=0
    for f in "$RUN"/gobuster/*.txt; do
      [[ -s "$f" ]] || continue
      gb_any=1
      echo "### $(basename "$f" .txt)"
      head -40 "$f"
    done
    [[ $gb_any -eq 1 ]] || echo "_none_"
    echo
    echo "## wpscan — WordPress findings"
    wp_any=0
    for f in "$RUN"/wpscan/*.json; do
      [[ -s "$f" ]] || continue
      wp_any=1
      echo "### $(basename "$f" .json)"
      python3 -I -c '
import sys,json
try: d=json.load(open(sys.argv[1]))
except Exception: sys.exit(0)
ver=(d.get("version") or {}).get("number")
if ver: print("- WordPress version: "+str(ver))
pl=d.get("plugins") or {}
for name in list(pl.keys())[:20]:
    vulns=(pl[name].get("vulnerabilities") or [])
    print("- plugin: "+name+"  (vulns: "+str(len(vulns))+")")
users=d.get("users") or {}
if users: print("- users: "+", ".join(list(users.keys())[:10]))
' "$f"
    done
    [[ $wp_any -eq 1 ]] || echo "_none (wpscan not installed, or no WordPress on scanned hosts)_"
    echo
    echo "## Files in this run"
    echo '```'
    (cd "$RUN" && find . -maxdepth 2 -type f | sort)
    echo '```'
    echo
    echo "---"
    echo "### Step 10 is Claude's job"
    echo "Open this digest and the raw files above in Claude Code and ask for the"
    echo "pentest analysis: triage nuclei by real exploitability, confirm/deny jsluice"
    echo "secrets, flag interesting ffuf paths & IDOR/auth surfaces, and draft findings"
    echo "with reproduction + remediation. Raw loot lives under: $RUN"
  } > "$DIGEST"
  ok "digest -> $DIGEST"
fi

# ------------------------------------------------------------------ done
echo
echo "${C_G}${C_B}âœ” pipeline complete${C_R}"
echo "   loot: ${C_B}$RUN${C_R}"
echo
echo "${C_B}Summary:${C_R}"
sed 's/^/   /' "$SUMMARY"
echo
echo "   Next: review ${C_B}$RUN/digest.md${C_R} (step 10 — Claude analysis)"
echo "         and     $RUN/BURP-HANDOFF.md (step 9 — manual testing)"
