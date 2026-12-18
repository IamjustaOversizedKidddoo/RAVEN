# RAVEN — OSINT engine (Reconnaissance And Vulnerability ENumeration)

One terminal command for **passive OSINT**. Point it at anything — a domain,
email, username, IP, phone number or file — and it auto-detects the type and
runs free, no-API-key intelligence gathering, then hands you a report and a
**REVENANT-compatible scope manifest**.

RAVEN is the *eyes*; [REVENANT](https://github.com/IamjustaOversizedKidddoo/REVENANT)
is the *hands*. RAVEN discovers the attack surface passively (legal to run against
anything, no WAF alerts); REVENANT attacks it, in scope.

> Built from two halves: the **engine** (`raven.py`, stdlib-only) + a merged
> **OSINT arsenal** (33-category taxonomy, tool catalog, and 10 methodology
> workflows under `osint/`).

## Why it's different

- **Passive-first** — OSINT sources and third-party APIs, minimal/zero target traffic.
- **Zero dependencies** — pure Python stdlib. No `pip install`. Runs anywhere Python 3.8+ exists.
- **One command** — `raven <target>` figures out the rest.

## Install

Already wired as the `raven` command (`~/.local/bin/raven`). Nothing to install for
OSINT. The optional **active** pipeline (`raven scan`) uses the Go tools from `setup.sh`.

```bash
bash /mnt/d/KaliGPT/recon/setup.sh        # only needed for `raven scan`
```

## Use

```bash
raven example.com              # domain: RDAP, DNS, SPF/DMARC, crt.sh subs, ports, wayback
raven 1.1.1.1                  # IP: RDAP/ASN, geo, reverse DNS, open ports, CVEs
raven user@example.com         # email: MX, Gravatar, breach pointer, username pivot
raven johndoe                  # username: ~20 platforms in parallel
raven +14155552671             # phone: country/validity hints
raven ./photo.jpg              # file: metadata / EXIF

raven categories               # browse the 33-category taxonomy
raven list emails              # tools in a category
raven search subdomain         # search the arsenal
raven workflow 3               # print the "domain recon" methodology playbook
raven install TruffleHog --run # install a cataloged tool
raven doctor                   # environment + connectivity check (+ API-key status)
raven report example.com       # render a styled HTML dossier from the latest saved run
raven report example.com --pdf # ... and export an identical, submittable PDF
raven report --open            # ... and open the newest dossier (PDF if built, else HTML)
raven run example.com --report --pdf   # one command: OSINT + HTML + PDF
raven scan <target> [...]      # hand off to the ACTIVE pipeline (raven.sh)

raven hunt example.com                              # OSINT -> scope manifest -> DRY-RUN REVENANT plan
raven hunt example.com --yes --profile web-dast     # authorize + LAUNCH the active REVENANT phase
```

## Handoff to REVENANT

`raven hunt` chains the two halves in one command: RAVEN runs passive OSINT, builds the
scope manifest from what it discovers, then hands that scope to **REVENANT** for the
active assessment.

- **It is gated.** Without `--yes` it does a **dry run** — it prints the exact REVENANT
  command and the in-scope hosts, and sends no active traffic. `--yes` is the explicit
  authorization to launch (REVENANT also enforces its own scope gate on top).
- **It finds REVENANT** in this order: `--revenant '<cmd>'` → `$RAVEN_REVENANT_CMD` →
  `revenant` on `PATH` → `$REVENANT_HOME/revenant.py` → `D:\REVENANT` → `~/REVENANT`.
  If none exist it prints the ready-to-run command instead of failing.
- **Flags:** `--profile {recon,web-dast,cloud-native,ad-identity,ai-reasoning,full-spectrum}`
  (default `recon`), `--llm-planner`, `--brute`, `--max-scope N` (cap `--allowed-domains`).

```bash
raven hunt portal.corp.local --profile web-dast --yes      # one-shot: see then strike
raven hunt 10.0.0.0/24 --profile recon                     # dry-run plan for a range
```

### What each module pulls (all passive / free)

| Target | Sources |
|--------|---------|
| domain | RDAP (registrar/dates/NS), DNS-over-HTTPS (A/AAAA/MX/NS/TXT/SOA), SPF+DMARC, crt.sh (CT subdomains), Shodan InternetDB (ports/CVEs), Wayback CDX, cloud-bucket discovery (S3/GCS/Azure), opt-in `--brute` DNS |
| ip | RDAP/ASN, reverse DNS, ipapi geo, Shodan InternetDB |
| email | MX validity, Gravatar, HIBP pointer, username pivot |
| username | parallel existence check across 34 platforms + GitHub profile & leaked commit-email intel |
| phone | country-code + length heuristics (suggests `phonenumbers`) |
| file | SHA-256/SHA-1/MD5 hashes + `exiftool` metadata if present |

### Opt-in API keys (keyless by default)

RAVEN needs **no keys** to run. Export a provider key and the matching module adds a
richer call; with no key that provider is silently skipped. Check status with `raven doctor`.

| Env var | Unlocks | Added to |
|---------|---------|----------|
| `SHODAN_API_KEY` | full host banners (services/versions/CVEs) beyond free InternetDB | ip, domain apex |
| `HIBP_API_KEY` | real Have I Been Pwned breach list | email |
| `VT_API_KEY` | VirusTotal reputation / malware verdicts | domain, ip, file (by SHA-256) |

```bash
export SHODAN_API_KEY=...   HIBP_API_KEY=...   VT_API_KEY=...
raven run example.com       # enrichment runs automatically when keys are present
```

## Output

Each run writes to `recon/loot/osint/<target>/<timestamp>/`:

```
report.json           # structured results
report.md             # readable report
report.html           # styled single-page dossier (via `raven report`)
report.pdf            # exact PDF of the dossier (via `--pdf`; needs Chrome/Chromium)
scope-manifest.json   # feed to REVENANT (domain runs only)
```

`raven report [target] [--open]` renders `report.html` — a self-contained
(no external assets) dossier themed to the red raven logo and written to be read
by anyone, technical or not: an **In Plain English** summary (RISK/CHECK/OK/INFO
findings), a **By the numbers** risk-tile strip (open ports, CVEs, subdomains,
public buckets, breaches, missing SPF/DMARC …), and per-section cards that each
open with a one-line plain-English explanation above the raw data.

Add `--pdf` for an **exact PDF** of the dossier — it is printed by headless
Chrome/Chromium, so it looks identical to the HTML (same theme, colours, layout).
If no Chromium engine is installed, RAVEN tells you the always-exact manual route:
open the HTML in Chrome/Edge → Ctrl+P → Save as PDF with *Background graphics* on.

## The arsenal (`osint/`)

- `categories.json` — 33 OSINT categories
- `tools.json` + `schema.json` — the cataloged tools
- `workflows/*.md` — 10 methodology playbooks (username, email, domain recon,
  subdomain discovery, image, social media, company, geolocation, threat intel, metadata)

## Legal

Passive OSINT on public data. The **active** `raven scan` pipeline must only be
pointed at systems you're authorized to test.
