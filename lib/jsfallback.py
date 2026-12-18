#!/usr/bin/env python3
"""
Fallback JS extractor for kgpt-recon step 6, used when jsluice can't be built
(needs CGO/gcc). Reads *.js from a directory and emits jsluice-compatible JSONL:
  urls    -> {"url": "..."}
  secrets -> {"kind": "...", "severity": "...", "data": {"match": "...", "file": "..."}}
Regex-based, so expect false positives — the digest labels them as candidates.
Run isolated:  python3 -I jsfallback.py <jsdir> <out_urls.jsonl> <out_secrets.jsonl>
"""
import sys, os, re, json, glob

if len(sys.argv) != 4:
    print("usage: jsfallback.py <jsdir> <out_urls> <out_secrets>", file=sys.stderr)
    sys.exit(1)
jsdir, out_urls, out_secrets = sys.argv[1], sys.argv[2], sys.argv[3]

# --- endpoint / URL patterns -------------------------------------------------
RE_ABS = re.compile(r'https?://[^\s"\'`<>()\\]{4,}')
# quoted relative paths that look like endpoints: "/api/users", '/v1/login'
RE_REL = re.compile(r'''["'`](/[A-Za-z0-9_\-./]{2,}(?:\?[^"'`]*)?)["'`]''')

# --- secret patterns (name, severity, compiled regex) ------------------------
SECRETS = [
    ("aws-access-key",   "high",   re.compile(r'AKIA[0-9A-Z]{16}')),
    ("aws-secret-key",   "high",   re.compile(r'(?i)aws.{0,20}?["\']([A-Za-z0-9/+=]{40})["\']')),
    ("google-api-key",   "high",   re.compile(r'AIza[0-9A-Za-z\-_]{35}')),
    ("gcp-oauth",        "medium", re.compile(r'[0-9]+-[0-9A-Za-z_]{32}\.apps\.googleusercontent\.com')),
    ("slack-token",      "high",   re.compile(r'xox[baprs]-[0-9A-Za-z-]{10,48}')),
    ("github-token",     "high",   re.compile(r'gh[pousr]_[0-9A-Za-z]{36,255}')),
    ("stripe-live-key",  "high",   re.compile(r'sk_live_[0-9a-zA-Z]{24,}')),
    ("stripe-pub-key",   "low",    re.compile(r'pk_live_[0-9a-zA-Z]{24,}')),
    ("jwt",              "medium", re.compile(r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}')),
    ("private-key",      "high",   re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----')),
    ("firebase-db",      "low",    re.compile(r'https?://[a-z0-9.-]+\.firebaseio\.com')),
    ("generic-secret",   "low",    re.compile(
        r'''(?i)(?:api[_-]?key|apikey|secret|token|passwd|password|auth[_-]?token|access[_-]?token)'''
        r'''["'`\s]*[:=]["'`\s]*["'`]([^"'`\s]{8,80})["'`]''')),
]

urls = set()
secret_rows = []

for path in sorted(glob.glob(os.path.join(jsdir, "*.js"))):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        continue
    base = os.path.basename(path)
    for m in RE_ABS.finditer(text):
        urls.add(m.group(0).rstrip('\\'))
    for m in RE_REL.finditer(text):
        urls.add(m.group(1))
    for kind, sev, rx in SECRETS:
        for m in rx.finditer(text):
            match = m.group(0)
            # trim noisy generic matches
            if kind == "generic-secret" and m.lastindex:
                val = m.group(1)
                if val.lower() in ("undefined", "null", "false", "true", "function"):
                    continue
                match = match[:120]
            secret_rows.append({
                "kind": kind,
                "severity": sev,
                "data": {"match": match[:200], "file": base},
            })

with open(out_urls, "w", encoding="utf-8") as fh:
    for u in sorted(urls):
        fh.write(json.dumps({"url": u}) + "\n")

# de-dup secrets on (kind, match)
seen = set()
with open(out_secrets, "w", encoding="utf-8") as fh:
    for row in secret_rows:
        key = (row["kind"], row["data"]["match"])
        if key in seen:
            continue
        seen.add(key)
        fh.write(json.dumps(row) + "\n")

print(f"jsfallback: {len(urls)} urls, {len(seen)} secret candidates", file=sys.stderr)
