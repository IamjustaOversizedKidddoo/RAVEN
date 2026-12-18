# RAVEN — integration roadmap (repo → RAVEN)

How the GitHub repo `IamjustaOversizedKidddoo/RAVEN` was folded into our RAVEN.

## 1. What was in the repo

It was an **OSINT catalog / framework skeleton** — reference material, not a runnable
tool. ~413 KB, 48 files:

| Part | Contents |
|------|----------|
| `database/categories.json` | **33-category** OSINT taxonomy (people, usernames, emails, domains, dns, subdomains, images, geolocation, metadata, companies, breach-intel, threat-intel, dark-web, network, infrastructure, phone, crypto, aviation, maritime, vehicles, news, archives, dorking, automation, recon, visualization, frameworks, misc…) |
| `database/tools.json` | **20 cataloged tools** (rich schema: install, usage, license, api-key flags, tags). 19 need no API key. |
| `database/schema.json` | JSON-schema for a tool entry |
| `docs/workflows/*.md` | **10 methodology playbooks** (username, email, domain recon, subdomain discovery, image, social, company, geolocation, threat-intel, metadata) |
| `docs/` | cheatsheets, methodology, references (stubs) |
| `scripts/` | `query_tools.py`, `validate_database.py`, `generate_indexes.py`, `check_duplicates.py` |
| `tools/<cat>/*.md` | one markdown page per cataloged tool |

**The gap:** the repo *describes* OSINT; it doesn't *do* OSINT. There is no engine —
nothing that takes a target and runs anything.

## 2. What I took vs left

| Taken ✓ | Why |
|---------|-----|
| `categories.json` | the organizing taxonomy — now powers `raven categories` / `list` |
| `tools.json` + `schema.json` | the arsenal — now powers `raven list` / `search` / `install` |
| `docs/workflows/*.md` (all 10) | the methodology — now `raven workflow <n>` |
| `query_tools.py` + docs | kept under `osint/` as reference |

| Left behind ✗ | Why |
|---------------|-----|
| `scripts/maintenance/*` (dedupe/index/validate) | repo-authoring tooling, not runtime |
| per-tool `tools/<cat>/*.md` pages | redundant with `tools.json`; the JSON is the source of truth |
| `.git`, CONTRIBUTING, SECURITY, LICENSE | repo metadata, not needed in the merge |

Everything taken now lives in **`recon/osint/`**.

## 3. What I built new (the engine the repo lacked)

**`recon/raven.py`** — a single, stdlib-only (zero `pip` deps) OSINT engine:

- **Target auto-detection** → domain / email / username / IP / phone / file
- **Passive, free, no-key modules** per type:
  - domain → RDAP, DNS-over-HTTPS, SPF/DMARC, crt.sh subdomains, Shodan InternetDB, Wayback
  - ip → RDAP/ASN, reverse DNS, geo, InternetDB
  - email → MX, Gravatar, HIBP pointer, username pivot
  - username → ~20 platforms in parallel
  - phone/file → heuristics / EXIF
- **Catalog layer** reading the merged JSON: `categories`, `list`, `search`, `workflow`, `install`, `doctor`
- **Output** → `loot/osint/<target>/<ts>/` with `report.json`, `report.md`, and a
  **`scope-manifest.json`** that REVENANT can ingest.

The old active pipeline (`raven.sh`) is retained as `raven scan`.

## 4. How it maps

```
repo/database/categories.json ──► osint/categories.json ──► raven categories | list
repo/database/tools.json      ──► osint/tools.json      ──► raven list | search | install
repo/database/schema.json     ──► osint/schema.json     ──► (catalog contract)
repo/docs/workflows/*.md       ──► osint/workflows/*.md  ──► raven workflow <n>
            (no equivalent)     ──► raven.py  (NEW)       ──► raven <target>   ← the engine
```

## 5. Roadmap / next

- [x] **Grow the arsenal** — ✅ +29 canonical tools (Sherlock, Maigret, OWASP Amass, subfinder, httpx, SpiderFoot, Recon-ng, theHarvester, holehe, h8mail, PhoneInfoga, Nmap, Shodan, ExifTool, Metagoofil, Maltego, snscrape, gau, …) → **49 tools across 24 categories** (was 20 in 11). Merged via a schema-validating, de-duping script. *(2026-12-12)*
- [x] **More modules** — ✅ GitHub intel (profile + leaked commit emails), S3/GCS/Azure bucket discovery, username list grown 20→34 platforms, opt-in `--brute` DNS subdomain brute. *(2026-12-12)*
- [x] **`raven → revenant` handoff** — ✅ `raven hunt <target>`: passive OSINT → scope manifest → gated REVENANT strike (`--yes` to launch, dry-run otherwise). Auto-locates REVENANT (PATH / `$RAVEN_REVENANT_CMD` / `$REVENANT_HOME` / `D:\REVENANT`). Real CLI learned from the REVENANT repo: `revenant scan <url> --profile <P> --allowed-domains <list> --output-dir <dir>`. *(2026-12-12)*
- [ ] **API-key layer (opt-in)** — Shodan/HIBP/VirusTotal when keys are present; stay keyless by default.
- [ ] **`raven report`** — merge multiple runs into one HTML/MD dossier.

> Principle kept throughout: RAVEN stays **passive** (legal to run anywhere, no target
> harm); REVENANT stays **active**. RAVEN sees, REVENANT strikes.
