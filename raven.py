#!/usr/bin/env python3
"""
RAVEN - Reconnaissance And Vulnerability ENumeration :: OSINT engine
====================================================================
One terminal command for passive OSINT. Auto-detects the target type
(domain / email / username / IP / phone / file) and runs free, no-API-key
intelligence modules, then browses the merged OSINT arsenal and emits a
REVENANT-compatible scope manifest.

Design goals:
  * stdlib ONLY  -> runs anywhere Python 3.8+ exists, no pip install
  * passive-first -> OSINT sources & third-party APIs, minimal target touch
  * graceful      -> every module degrades to "n/a" instead of crashing

Usage:
  raven <target>                 # auto-detect + run OSINT
  raven run <target> [--json]
  raven list [category]          # browse the arsenal
  raven search <keyword>
  raven categories
  raven workflow [name|number]   # print a methodology playbook
  raven install <tool> [--run]
  raven doctor
  raven scan <target> [args...]  # hand off to the active pipeline (raven.sh)
"""
import sys, os, re, json, ssl, socket, hashlib, argparse, time, subprocess, shlex, html, glob
import urllib.request, urllib.parse, urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
OSINT_DIR  = os.path.join(SCRIPT_DIR, "osint")
LOOT_DIR   = os.path.join(SCRIPT_DIR, "loot", "osint")
UA = "RAVEN-OSINT/1.0 (+passive recon; generic client)"
TIMEOUT = 12
_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE   # OSINT endpoints; we read, never auth

# ----------------------------------------------------------------- styling
def _tty(): return sys.stdout.isatty()
class C:
    R="\033[0m"; B="\033[1m"; DIM="\033[2m"
    CY="\033[36m"; MG="\033[35m"; GR="\033[32m"; YL="\033[33m"; RD="\033[31m"; BL="\033[34m"
    @classmethod
    def off(cls):
        for k in ("R","B","DIM","CY","MG","GR","YL","RD","BL"): setattr(cls,k,"")
if not _tty() or os.environ.get("NO_COLOR"): C.off()

def print_banner():
    """Red RAVEN logo on startup -> stderr, so stdout/--json/pipes stay clean."""
    try: art=open(os.path.join(OSINT_DIR,"banner.txt"),encoding="utf-8").read().rstrip("\n")
    except Exception: return
    color = sys.stderr.isatty() and not os.environ.get("NO_COLOR")
    if "\033[" in art:
        # self-colored banner (24-bit ANSI): print raw on a tty, strip codes when piped
        if not color: art = re.sub(r"\033\[[0-9;]*m", "", art)
        sys.stderr.write(art + ("\033[0m\n\n" if color else "\n\n"))
    else:
        red = "\033[1;31m" if color else ""
        rst = "\033[0m" if red else ""
        sys.stderr.write(f"{red}{art}{rst}\n\n")

def hdr(t):  print(f"\n{C.MG}{C.B}== {t} =={C.R}")
def ok(t):   print(f"  {C.GR}+{C.R} {t}")
def info(t): print(f"  {C.CY}>{C.R} {t}")
def warn(t): print(f"  {C.YL}!{C.R} {t}", file=sys.stderr)
def dim(t):  print(f"  {C.DIM}{t}{C.R}")

# ----------------------------------------------------------------- http
def http(url, data=None, headers=None, method=None, timeout=TIMEOUT):
    h={"User-Agent":UA,"Accept":"*/*"}
    if headers: h.update(headers)
    if isinstance(data,(dict,list)):
        data=json.dumps(data).encode(); h.setdefault("Content-Type","application/json")
    elif isinstance(data,str): data=data.encode()
    req=urllib.request.Request(url,data=data,headers=h,method=method)
    try:
        with urllib.request.urlopen(req,timeout=timeout,context=_SSL) as r:
            return r.status, r.read().decode("utf-8","replace")
    except urllib.error.HTTPError as e:
        try: body=e.read().decode("utf-8","replace")
        except Exception: body=""
        return e.code, body
    except Exception:
        return None, None

def jget(url, **kw):
    s,b=http(url,**kw)
    if b:
        try: return s,json.loads(b)
        except Exception: return s,None
    return s,None

_RTYPE={"A":1,"NS":2,"CNAME":5,"SOA":6,"PTR":12,"MX":15,"TXT":16,"AAAA":28,"DS":43,"CAA":257}
def doh(name, rtype="A"):
    """DNS over HTTPS (Google) - no local resolver needed. Returns only answers of the asked type."""
    s,d=jget(f"https://dns.google/resolve?name={urllib.parse.quote(name)}&type={rtype}")
    out=[]; want=_RTYPE.get(rtype)
    if d and "Answer" in d:
        for a in d["Answer"]:
            if want and a.get("type")!=want: continue      # drop CNAME hops etc.
            out.append(a.get("data","").strip('"'))
    return out

def have(cmd):
    from shutil import which
    return which(cmd) is not None

def run(cmd, timeout=60):
    try:
        p=subprocess.run(cmd,capture_output=True,text=True,timeout=timeout)
        return p.returncode,p.stdout,p.stderr
    except Exception as e:
        return 1,"",str(e)

# ----------------------------------------------------------------- osint helpers
GH_API="https://api.github.com"
def gh_intel(user):
    """Public GitHub profile + emails leaked in public push events. No key (rate-limited)."""
    s,u=jget(f"{GH_API}/users/{urllib.parse.quote(user)}")
    if not isinstance(u,dict) or u.get("message")=="Not Found" or "login" not in u:
        return None
    out={"profile":{k:u.get(k) for k in ("name","company","blog","location","email",
         "bio","twitter_username","public_repos","followers","created_at")},
         "url":u.get("html_url")}
    s,ev=jget(f"{GH_API}/users/{urllib.parse.quote(user)}/events/public?per_page=100")
    emails={}
    if isinstance(ev,list):
        for e in ev:
            if e.get("type")=="PushEvent":
                for c in e.get("payload",{}).get("commits",[]):
                    a=c.get("author",{}); em=(a.get("email") or "")
                    if em and "noreply" not in em and "@" in em:
                        emails.setdefault(em,a.get("name",""))
    out["commit_emails"]=[{"email":k,"name":v} for k,v in emails.items()]
    return out

CLOUD_BUCKETS=[("S3","https://{b}.s3.amazonaws.com/"),
               ("GCS","https://storage.googleapis.com/{b}/"),
               ("Azure","https://{b}.blob.core.windows.net/{b}?restype=container&comp=list")]
_BUCKET_PERMS=["{l}","{l}-backup","{l}-backups","{l}-dev","{l}-prod","{l}-staging","{l}-assets",
    "{l}-static","{l}-media","{l}-data","{l}-files","{l}-uploads","{l}-public","{l}-private",
    "{l}-logs","{l}-cdn","{l}-app","{l}-api","www-{l}","{l}-www"]
def bucket_discovery(label):
    """Guess & probe cloud buckets from the org label. Hits providers, not the target."""
    hits=[]
    def chk(b):
        for prov,tpl in CLOUD_BUCKETS:
            s,_=http(tpl.format(b=b),method="GET",timeout=7)
            if s==200:  hits.append({"provider":prov,"bucket":b,"url":tpl.format(b=b),"public":True})
            elif s==403:hits.append({"provider":prov,"bucket":b,"url":tpl.format(b=b),"public":False})
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(chk,[p.format(l=label) for p in _BUCKET_PERMS]))
    return hits

_BRUTE_WORDS=["www","mail","remote","blog","webmail","ns1","ns2","smtp","secure","vpn","api","dev",
    "staging","test","portal","admin","gitlab","git","jenkins","jira","confluence","m","shop","app",
    "apps","beta","demo","cdn","assets","static","img","docs","support","help","status","dashboard",
    "internal","intranet","corp","owa","autodiscover","cpanel","mysql","db","backup","old","new","dns"]
def dns_brute(domain):
    """Resolve a small subdomain wordlist via public DoH (semi-active)."""
    found=[]
    def chk(w):
        host=f"{w}.{domain}"; a=doh(host,"A")
        if a: found.append({"host":host,"a":a})
    with ThreadPoolExecutor(max_workers=20) as ex:
        list(ex.map(chk,_BRUTE_WORDS))
    return found

# ----------------------------------------------------------------- opt-in API keys
# RAVEN is 100% keyless by default. Export a provider key and the matching module
# adds a richer enrichment call; with no key that provider is silently skipped.
KEY_ENV={
    "shodan":["SHODAN_API_KEY","RAVEN_SHODAN_KEY"],
    "hibp":  ["HIBP_API_KEY","HAVEIBEENPWNED_API_KEY","RAVEN_HIBP_KEY"],
    "vt":    ["VT_API_KEY","VIRUSTOTAL_API_KEY","RAVEN_VT_KEY"],
}
def key(provider):
    for e in KEY_ENV.get(provider,[]):
        v=os.environ.get(e)
        if v and v.strip(): return v.strip()
    return None
def keys_present(): return {p:bool(key(p)) for p in KEY_ENV}

def enrich_shodan(ip, R):
    """Full Shodan host record (opt-in; richer than the free InternetDB)."""
    k=key("shodan")
    if not k: return
    s,d=jget(f"https://api.shodan.io/shodan/host/{urllib.parse.quote(ip)}?key={urllib.parse.quote(k)}")
    if not isinstance(d,dict) or d.get("error"):
        warn(f"Shodan[{ip}]: {d.get('error') if isinstance(d,dict) else 'lookup failed (key/rate-limit)'}"); return
    svc=[{"port":m.get("port"),"transport":m.get("transport"),"product":m.get("product"),
          "version":m.get("version"),"cpe":m.get("cpe"),
          "module":(m.get("_shodan") or {}).get("module")} for m in d.get("data",[])]
    vulns=sorted(d.get("vulns") or [])
    R.setdefault("shodan",{})[ip]={
        "org":d.get("org"),"isp":d.get("isp"),"os":d.get("os"),
        "ports":d.get("ports",[]),"hostnames":d.get("hostnames",[]),
        "tags":d.get("tags",[]),"vulns":vulns,"services":svc,"last_update":d.get("last_update")}
    ok(f"Shodan[{ip}]: {len(svc)} service banner(s)  org={d.get('org') or 'n/a'}")
    if vulns: warn(f"Shodan[{ip}] CVEs: "+", ".join(vulns[:10]))

def enrich_hibp(email, R):
    """Have I Been Pwned breach list (opt-in; needs a valid HIBP key)."""
    k=key("hibp")
    if not k: return
    s,d=jget(f"https://haveibeenpwned.com/api/v3/breachedaccount/{urllib.parse.quote(email)}"
             "?truncateResponse=false", headers={"hibp-api-key":k})
    if s==404:
        R["hibp"]={"breached":False,"breaches":[]}; ok("HIBP: no breaches for this address"); return
    if not isinstance(d,list):
        warn(f"HIBP: lookup failed (status {s}; check key / rate-limit)"); return
    br=[{"name":b.get("Name"),"domain":b.get("Domain"),"date":b.get("BreachDate"),
         "pwned":b.get("PwnCount"),"data":b.get("DataClasses",[])} for b in d]
    R["hibp"]={"breached":True,"count":len(br),"breaches":br}
    warn(f"HIBP: {len(br)} breach(es)")
    for b in br[:12]: dim(f"{b['name']} ({b['date']}) -> {', '.join((b['data'] or [])[:6])}")

def enrich_vt(kind, value, R):
    """VirusTotal reputation (opt-in). kind in domains|ip_addresses|files."""
    k=key("vt")
    if not k: return
    s,d=jget(f"https://www.virustotal.com/api/v3/{kind}/{urllib.parse.quote(value)}",
             headers={"x-apikey":k})
    if not isinstance(d,dict) or "data" not in d:
        if s==404: info(f"VirusTotal[{value}]: no record"); return
        warn(f"VirusTotal[{value}]: lookup failed (status {s}; check key / quota)"); return
    at=d["data"].get("attributes",{}); st=at.get("last_analysis_stats",{}) or {}
    rep={"malicious":st.get("malicious",0),"suspicious":st.get("suspicious",0),
         "harmless":st.get("harmless",0),"undetected":st.get("undetected",0),
         "reputation":at.get("reputation")}
    R.setdefault("virustotal",{})[value]=rep
    flags=rep["malicious"]+rep["suspicious"]
    (warn if flags else ok)(f"VirusTotal[{value}]: {rep['malicious']} malicious / "
                            f"{rep['suspicious']} suspicious vendor flag(s)")

# ----------------------------------------------------------------- detect
EMAIL_RE=re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
IPV4_RE =re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
DOM_RE  =re.compile(r"^(?=.{1,253}$)([a-zA-Z0-9_](-?[a-zA-Z0-9_])*\.)+[a-zA-Z]{2,}$")
PHONE_RE=re.compile(r"^\+?[0-9][0-9\-\s().]{6,}$")

def detect(t):
    raw=t.strip()
    if os.path.isfile(raw): return "file"
    if raw.startswith(("http://","https://")):
        return "domain"
    if EMAIL_RE.match(raw): return "email"
    if IPV4_RE.match(raw) and all(0<=int(x)<=255 for x in raw.split(".")): return "ip"
    if ":" in raw and re.match(r"^[0-9a-fA-F:]+$",raw): return "ip"
    if PHONE_RE.match(raw) and sum(c.isdigit() for c in raw)>=7 and "." not in raw.replace("+",""):
        return "phone"
    if DOM_RE.match(raw): return "domain"
    return "username"

def host_of(t):
    t=re.sub(r"^[a-z]+://","",t); return t.split("/")[0].split(":")[0]

# ----------------------------------------------------------------- modules
# ----------------------------------------------------------------- deep domain helpers (all passive)
_MULTI_TLD={"co.uk","org.uk","ac.uk","gov.uk","com.au","net.au","org.au","co.in","org.in","net.in",
            "ac.in","gov.in","edu.in","res.in","co.jp","com.br","com.cn","com.sg","edu.sg","co.nz",
            "co.za","com.mx","com.tr","com.pk","edu.pk","com.my","com.ph","com.ng","co.id"}
def apex_of(d):
    """Registered (parent) domain: icloud.icloudems.com -> icloudems.com."""
    p=d.lower().strip(".").split(".")
    if len(p)>=3 and ".".join(p[-2:]) in _MULTI_TLD: return ".".join(p[-3:])
    return ".".join(p[-2:]) if len(p)>=2 else d

def _days_until(s):
    try:
        import datetime as _dt
        return (_dt.date.fromisoformat(str(s)[:10])-_dt.date.today()).days
    except Exception: return None

def _match(val, table):
    v=(val or "").lower()
    for needle,name in table:
        if needle in v: return name
    return None

_NS_PROVIDERS=[("cloudflare","Cloudflare"),("awsdns","Amazon Route 53"),("azure-dns","Microsoft Azure DNS"),
 ("googledomains","Google Domains"),("domaincontrol","GoDaddy"),("registrar-servers","Namecheap"),
 ("nsone","NS1"),("dnsimple","DNSimple"),("digitalocean","DigitalOcean"),("linode","Linode"),
 ("hostinger","Hostinger"),("bluehost","Bluehost"),("hostgator","HostGator"),("akam","Akamai"),
 ("ultradns","UltraDNS"),("dynect","Oracle Dyn"),("wixdns","Wix"),("squarespace","Squarespace"),
 ("vercel-dns","Vercel"),("netlify","Netlify"),("zoho","Zoho"),("he.net","Hurricane Electric"),
 ("worldnic","Network Solutions"),("name.com","Name.com"),("gandi","Gandi"),("ovh","OVH"),
 ("hetzner","Hetzner"),("bigrock","BigRock"),("znetlive","ZNetLive"),("porkbun","Porkbun"),
 ("google.com","Google Cloud DNS")]
_MX_PROVIDERS=[("google.com","Google Workspace"),("googlemail.com","Google Workspace"),
 ("protection.outlook","Microsoft 365"),("outlook.com","Microsoft 365"),("zoho","Zoho Mail"),
 ("protonmail","Proton Mail"),("mimecast","Mimecast"),("pphosted","Proofpoint"),("barracuda","Barracuda"),
 ("messagelabs","Broadcom / Symantec"),("secureserver.net","GoDaddy Mail"),("titan.email","Titan"),
 ("yandex","Yandex"),("mailgun","Mailgun"),("sendgrid","SendGrid"),("amazonaws","Amazon SES"),
 ("icloud.com","iCloud Mail"),("rediffmail","Rediffmail"),("hostinger","Hostinger Mail"),("fastmail","Fastmail")]
_TXT_SERVICES=[("google-site-verification","Google (Search Console / Workspace)"),("ms=","Microsoft 365"),
 ("facebook-domain-verification","Meta / Facebook"),("apple-domain-verification","Apple"),
 ("atlassian-domain-verification","Atlassian"),("docusign","DocuSign"),("adobe-idp-site-verification","Adobe"),
 ("zoom-domain-verification","Zoom"),("zoom_verify","Zoom"),("stripe-verification","Stripe"),("hubspot","HubSpot"),
 ("globalsign","GlobalSign"),("amazonses","Amazon SES"),("mailchimp","Mailchimp"),("brevo-code","Brevo"),
 ("sendinblue","Brevo / Sendinblue"),("zoho-verification","Zoho"),("yandex-verification","Yandex"),
 ("onetrust","OneTrust"),("slack-domain-verification","Slack"),("dropbox-domain-verification","Dropbox"),
 ("canva-site-verification","Canva"),("miro-verification","Miro"),("webexdomainverification","Cisco Webex"),
 ("cisco-ci-domain-verification","Cisco"),("knowbe4","KnowBe4"),("teamviewer","TeamViewer"),
 ("openai-domain-verification","OpenAI"),("github-verification","GitHub"),("pinterest-site-verification","Pinterest"),
 ("twilio","Twilio"),("postmark","Postmark"),("klaviyo","Klaviyo"),("salesforce","Salesforce"),
 ("freshdesk","Freshdesk"),("zendesk","Zendesk"),("intercom","Intercom"),("razorpay","Razorpay"),("paytm","Paytm")]
_SPF_SERVICES=[("_spf.google.com","Google Workspace"),("spf.protection.outlook.com","Microsoft 365"),
 ("zoho","Zoho Mail"),("sendgrid","SendGrid"),("mailgun","Mailgun"),("amazonses","Amazon SES"),
 ("mcsv.net","Mailchimp"),("mailchimp","Mailchimp"),("hubspot","HubSpot"),("salesforce","Salesforce"),
 ("freshdesk","Freshdesk"),("zendesk","Zendesk"),("sendinblue","Brevo"),("secureserver.net","GoDaddy Mail"),
 ("pphosted","Proofpoint"),("mimecast","Mimecast"),("rediffmail","Rediffmail"),("titan.email","Titan")]
_HOST_PROVIDERS=[("cloudfront","Amazon CloudFront (CDN)"),("elb.amazonaws","AWS Load Balancer"),
 ("amazon","Amazon Web Services"),("aws","Amazon Web Services"),("azurewebsites","Azure App Service"),
 ("azureedge","Azure CDN"),("azurefd","Azure Front Door"),("microsoft","Microsoft Azure"),("azure","Microsoft Azure"),
 ("googleusercontent","Google Cloud"),("google","Google Cloud"),("cloudflare","Cloudflare"),
 ("akamai","Akamai"),("linode","Akamai / Linode"),("fastly","Fastly"),("digitalocean","DigitalOcean"),
 ("hetzner","Hetzner"),("ovh","OVH"),("oracle","Oracle Cloud"),("alibaba","Alibaba Cloud"),
 ("tencent","Tencent Cloud"),("vultr","Vultr"),("contabo","Contabo"),("hostinger","Hostinger"),
 ("godaddy","GoDaddy"),("bluehost","Bluehost"),("vercel","Vercel"),("netlify","Netlify"),
 ("github","GitHub Pages"),("heroku","Heroku"),("e2e","E2E Networks"),("ctrls","CtrlS"),
 ("tata","Tata Communications"),("reliance","Reliance Jio"),("bharti","Airtel")]

def rdap_domain(d):
    s,rd=jget(f"https://rdap.org/domain/{d}")
    if not isinstance(rd,dict) or rd.get("errorCode") or "ldhName" not in rd: return None
    reg=""; abuse=""
    for e in rd.get("entities",[]):
        if "registrar" not in e.get("roles",[]): continue
        vc=(e.get("vcardArray") or [None,[]])
        for v in (vc[1] if len(vc)>1 else []):
            if v and v[0]=="fn" and len(v)>3: reg=v[3]
        for sub in e.get("entities",[]):
            if "abuse" in sub.get("roles",[]):
                svc=(sub.get("vcardArray") or [None,[]])
                for v in (svc[1] if len(svc)>1 else []):
                    if v and v[0]=="email" and len(v)>3: abuse=v[3]
    ev={e.get("eventAction"):e.get("eventDate") for e in rd.get("events",[])}
    return {"source":"RDAP (registry)","registrar":reg,"abuse_contact":abuse or None,
            "created":ev.get("registration"),"expires":ev.get("expiration"),"updated":ev.get("last changed"),
            "status":rd.get("status",[]),
            "nameservers":[n.get("ldhName","").lower() for n in rd.get("nameservers",[])]}

def whois_domain(d):
    """Registry WHOIS (local whois client -> whois servers; never the target)."""
    if not have("whois"): return None
    rc,out,_=run(["whois",d],timeout=15)
    if not out: return None
    lines=[l.partition(":") for l in out.splitlines()]
    def grab(*keys):
        for k,_,v in lines:
            if k.strip().lower() in keys and v.strip(): return v.strip()
    def grab_all(*keys):
        return sorted({v.strip().split()[0].lower() for k,_,v in lines if k.strip().lower() in keys and v.strip()})
    reg=grab("registrar"); created=grab("creation date","created","registered on")
    if not reg and not created: return None
    return {"source":"WHOIS (registry)","registrar":reg,
            "abuse_contact":grab("registrar abuse contact email"),"created":created,
            "expires":grab("registry expiry date","registrar registration expiration date","expiry date","expires"),
            "updated":grab("updated date","last updated"),"status":grab_all("domain status"),
            "nameservers":grab_all("name server","nserver"),
            "registrant_org":grab("registrant organization"),"registrant_country":grab("registrant country")}

def _tags(rec):
    out={}
    for part in rec.split(";"):
        k,_,v=part.partition("=")
        if k.strip(): out[k.strip().lower()]=v.strip()
    return out

_DMARC_LABEL={"none":"none — monitor only, forged mail is still delivered",
              "quarantine":"quarantine — forged mail goes to spam","reject":"reject — forged mail is blocked"}
def mail_posture(d, apex, txt, has_mx):
    """SPF / DMARC (with parent-domain inheritance) / common DKIM selectors, via public DNS."""
    spf_recs=[t for t in txt if t.lower().startswith("v=spf1")]
    spf=spf_recs[0] if spf_recs else None
    out={"receives_mail":has_mx,"spf_record":spf,"spf_record_count":len(spf_recs)}
    if spf:
        m=re.search(r"([~\-?+])?all\b",spf)
        q=(m.group(1) or "+") if m else None
        out["spf_qualifier"]=q
        out["spf_all"]={"-":"-all — strict: everyone else is rejected","~":"~all — soft-fail: others are marked suspicious",
                        "?":"?all — neutral: gives no protection","+":"+all — anyone may send (dangerous)"}.get(q,"no 'all' rule")
        out["spf_includes"]=re.findall(r"include:([^\s]+)",spf)
        out["spf_lookups"]=len(re.findall(r"(?:\binclude:|\ba\b|\ba:|\bmx\b|\bmx:|\bptr\b|\bexists:|\bredirect=)",spf))
    src=d
    dm=[t.replace('" "','') for t in doh("_dmarc."+d,"TXT") if t.lower().replace(" ","").startswith("v=dmarc1")]
    if not dm and apex!=d:
        dm=[t.replace('" "','') for t in doh("_dmarc."+apex,"TXT") if t.lower().replace(" ","").startswith("v=dmarc1")]; src=apex
    if dm:
        tg=_tags(dm[0]); pol=(tg.get("sp") if src!=d and tg.get("sp") else tg.get("p")) or ""
        out.update(dmarc_record=dm[0],dmarc_found_at="_dmarc."+src,dmarc_inherited=(src!=d),
                   dmarc_policy=pol.lower(),dmarc_policy_label=_DMARC_LABEL.get(pol.lower(),pol),
                   dmarc_pct=tg.get("pct","100"),dmarc_reports_to=tg.get("rua"))
    else:
        out.update(dmarc_record=None)
    found=[]
    def chk(sel):
        n=f"{sel}._domainkey.{d}"
        if any("p=" in x for x in doh(n,"TXT")) or doh(n,"CNAME"): found.append(sel)
    sels=["google","selector1","selector2","default","k1","k2","s1","s2","dkim","mail",
          "smtp","zoho","mandrill","mxvault","sig1","everlytickey1"]
    with ThreadPoolExecutor(max_workers=8) as ex: list(ex.map(chk,sels))
    out["dkim_selectors_found"]=sorted(found)
    out["dkim_note"]="Only common DKIM selector names are checked; signing may still exist under a custom selector."
    return out

def dns_security(d, apex):
    caa=doh(d,"CAA"); src=d
    if not caa and apex!=d: caa=doh(apex,"CAA"); src=apex
    ds=doh(apex,"DS")
    return {"dnssec":bool(ds),"ds_records":ds,"caa":caa,"caa_found_at":src if caa else None}

def ip_intel(ip, hint=""):
    """Who hosts this IP, where, and what third-party scanners saw open on it."""
    o={"ip":ip}
    s,g=jget(f"https://ipapi.co/{ip}/json/")
    if isinstance(g,dict) and not g.get("error") and g.get("org"):
        o.update(org=g.get("org"),asn=g.get("asn"),city=g.get("city"),region=g.get("region"),country=g.get("country_name"))
    else:
        s,rd=jget(f"https://rdap.org/ip/{ip}")
        if isinstance(rd,dict):
            o.update(org=rd.get("name"),country=rd.get("country"),
                     netblock=f"{rd.get('startAddress')} - {rd.get('endAddress')}")
    try: o["reverse_dns"]=socket.gethostbyaddr(ip)[0]
    except Exception: o["reverse_dns"]=None
    o["hosting"]=_match(" ".join(filter(None,[o.get("org"),o.get("reverse_dns"),hint])),_HOST_PROVIDERS)
    s,idb=jget(f"https://internetdb.shodan.io/{ip}")
    if isinstance(idb,dict) and "ports" in idb:
        o.update(ports=idb.get("ports",[]),vulns=idb.get("vulns",[]),cpes=idb.get("cpes",[]),tags=idb.get("tags",[]))
    return o

def cert_stats(rows, d):
    """Certificate-transparency summary for certs that name this exact host."""
    parent=d.split(".",1)[1] if d.count(".")>=2 else d
    def covers(nv):
        return any(l.strip()==d or l.strip()=="*."+parent for l in str(nv).lower().split("\n"))
    seen={}
    for r in rows:
        if covers(r.get("name_value","")): seen.setdefault(r.get("id"),r)
    if not seen: return {"total_certificates":0,"note":f"No public certificate names {d} directly."}
    issuers={}; nb=[]; na=[]; recent=[]
    for r in seen.values():
        m=re.search(r'O="?([^,"]+)',r.get("issuer_name",""))
        org=m.group(1).strip() if m else (r.get("issuer_name","")[:40] or "unknown")
        issuers[org]=issuers.get(org,0)+1
        f=(r.get("not_before") or "")[:10]; t_=(r.get("not_after") or "")[:10]
        if f: nb.append(f)
        if t_: na.append(t_)
        recent.append({"issued":f,"expires":t_,"issuer":org,
                       "names":", ".join(sorted(set(str(r.get("name_value","")).lower().split("\n"))))[:90]})
    recent.sort(key=lambda x:x["issued"],reverse=True)
    exp=max(na) if na else None
    return {"total_certificates":len(seen),"first_seen":min(nb) if nb else None,
            "latest_issued":max(nb) if nb else None,"current_expiry":exp,"days_to_expiry":_days_until(exp),
            "issuers":dict(sorted(issuers.items(),key=lambda x:-x[1])),"recent":recent[:12]}

def host_map(hosts, cap=60):
    """What each discovered name resolves to (public DoH only). Flags CNAMEs that go nowhere."""
    res=[]
    def chk(h):
        a=doh(h,"A"); c=[x.rstrip(".") for x in doh(h,"CNAME")]
        st="resolves" if a else ("dangling CNAME? — check" if c else "does not resolve")
        res.append({"host":h,"status":st,"resolves":bool(a),"ips":a,"cname":c[0] if c else None})
    with ThreadPoolExecutor(max_workers=16) as ex: list(ex.map(chk,list(dict.fromkeys(hosts))[:cap]))
    return sorted(res,key=lambda x:(not x["resolves"],x["host"]))

_SENSITIVE=re.compile(r"(/admin\b|/administrator|/login\b|/signin|/sign-in|/auth(?:/|\?|$)|/oauth|/sso\b|"
    r"/api(?:[/?-]|$)|graphql|swagger|openapi|/upload(?:/|\?|$)|backup|\.bak\b|\.old\b|\.sql\b|\.zip\b|"
    r"\.tar\b|\.gz\b|\.env\b|\.git/|\.svn|/config\b|\.ini\b|\.log\b|debug|phpinfo|phpmyadmin|wp-admin|"
    r"wp-login|reset|password|passwd|token|secret|apikey|api_key|/internal\b|dashboard|"
    r"\.xlsx?\b|\.csv\b|\.pdf\b|\.docx?\b)",re.I)
_STATIC_EXT=re.compile(r"\.(jpe?g|png|gif|webp|svg|ico|bmp|avif|css|js|map|woff2?|ttf|eot|otf|mp4|mp3|webm)$",re.I)
def _sensitive(u):
    """Path-only match; ignores images/CSS/fonts so 'login-bg.jpg' or '/authentic-tour' don't count."""
    try:
        p=urllib.parse.urlparse(u); path=p.path or "/"
        if _STATIC_EXT.search(path): return False
        return bool(_SENSITIVE.search(path+("?"+p.query if p.query else "")))
    except Exception: return False

_NONPROD=re.compile(r"(?:^|[.-])(test|testing|dev|devel|develop|staging|stage|stg|uat|qa|sandbox|demo|beta|preprod|pre-prod)(?:\d*)(?:[.-]|$)",re.I)
def _nonprod_hosts(R):
    """Publicly-resolving hosts whose names say test / dev / staging / uat …"""
    apex=R.get("apex_domain") or R.get("domain") or ""
    out=[]
    for h in R.get("host_map") or []:
        name=h.get("host",""); label=name[:-len(apex)-1] if apex and name.endswith("."+apex) else ""
        if h.get("resolves") and label and _NONPROD.search(label): out.append(name)
    return out
def wayback_analysis(d):
    """Internet Archive history for the host: timeline, file types, status codes, sensitive-looking URLs."""
    base={"output":"json","fl":"timestamp,original,mimetype,statuscode","collapse":"urlkey","limit":"2000"}
    wb=None; status=None
    for q in ({"url":d,"matchType":"domain"},{"url":f"{d}/*"}):   # full query, then a lighter fallback
        for attempt in range(2):
            status,wb=jget("http://web.archive.org/cdx/search/cdx?"+urllib.parse.urlencode({**q,**base}),timeout=25)
            if isinstance(wb,list): break
            time.sleep(3)
        if isinstance(wb,list): break
    if not isinstance(wb,list):     # archive down / rate-limited: say so, never report a false zero
        return None,{"unavailable":True,"note":f"The Internet Archive did not answer (HTTP {status or 'timeout'}) during the scan, so this site's history was not checked. Re-run later to include it."}
    if len(wb)<2: return [],{"total_unique_urls":0,"note":"The Internet Archive has no saved pages for this host."}
    rows=[r for r in wb[1:] if len(r)>=4]
    urls=[r[1] for r in rows]; ts=sorted(r[0] for r in rows if r[0])
    fmt=lambda t:f"{t[:4]}-{t[4:6]}-{t[6:8]}"
    exts={}; codes={}; hosts=set(); years={}
    for r in rows:
        try: pu=urllib.parse.urlparse(r[1])
        except Exception: continue
        if pu.hostname: hosts.add(pu.hostname.lower())
        m=re.search(r"\.([a-z0-9]{1,5})$",pu.path.lower())
        e=m.group(1) if m else "(page)"; exts[e]=exts.get(e,0)+1
        codes[r[3]]=codes.get(r[3],0)+1; years[r[0][:4]]=years.get(r[0][:4],0)+1
    sens=[u for u in urls if _sensitive(u)]
    return urls,{"total_unique_urls":len(urls),"first_capture":fmt(ts[0]) if ts else None,
        "last_capture":fmt(ts[-1]) if ts else None,"captures_by_year":dict(sorted(years.items())),
        "hosts_seen":sorted(hosts)[:40],"file_types":dict(sorted(exts.items(),key=lambda x:-x[1])[:12]),
        "http_status":dict(sorted(codes.items(),key=lambda x:-x[1])),
        "interesting_count":len(sens),"interesting_urls":sens[:80]}

def subfinder_enum(apex, timeout=60):
    """Passive subdomain enumeration via subfinder (OSINT sources only — no contact
    with the target), when the binary is present. Returns a set of hostnames under
    `apex`. Best-effort: any failure yields an empty set so RAVEN runs without it."""
    import shutil, subprocess
    binp=shutil.which("subfinder")
    if not binp: return set()
    try:
        # -silent: hosts only; default sources are passive (3rd-party APIs/CT/DNS DBs).
        p=subprocess.run([binp,"-silent","-all","-d",apex],
                         capture_output=True,text=True,timeout=timeout)
    except Exception:
        return set()
    out=set()
    for line in (p.stdout or "").splitlines():
        h=line.strip().lower().lstrip("*.")
        if h and re.fullmatch(r"[a-z0-9.-]+",h) and (h==apex or h.endswith("."+apex)):
            out.add(h)
    return out

def m_domain(target, R):
    d=host_of(target).lower().rstrip("."); R["domain"]=d
    apex=apex_of(d); R["apex_domain"]=apex
    hdr(f"Domain intelligence :: {d}")
    if apex!=d: info(f"parent (registered) domain: {apex}")

    # 1) registration — RDAP, WHOIS fallback (registry data; never the target)
    reg=rdap_domain(apex) or whois_domain(apex)
    if reg:
        R["registration"]=reg
        ok(f"registrar: {reg.get('registrar') or 'n/a'}   [{reg['source']}]")
        if reg.get("created"): info(f"registered: {reg['created']}")
        if reg.get("expires"): info(f"expires:    {reg['expires']}")
    else:
        warn("registration: no RDAP/WHOIS data")

    # 2) DNS (public resolver over HTTPS)
    rec={}
    for rt in ("A","AAAA","CNAME","MX","NS","TXT","SOA"):
        v=doh(d,rt)
        if v: rec[rt]=v
    if apex!=d:
        for rt in ("NS","MX","TXT"):
            v=doh(apex,rt)
            if v: rec[f"{rt} (parent)"]=v
    R["dns"]=rec
    if rec.get("CNAME"): ok("CNAME: "+", ".join(rec["CNAME"]))
    if rec.get("A"): ok("A: "+", ".join(rec["A"]))
    if rec.get("MX"): info("MX: "+", ".join(rec["MX"]))

    # 3) email setup & anti-spoofing
    txt_d=[t.replace('" "','') for t in rec.get("TXT",[])]
    mail=mail_posture(d, apex, txt_d, bool(rec.get("MX")))
    R["mail"]=mail
    R["email_security"]={"spf":bool(mail.get("spf_record")),"dmarc":bool(mail.get("dmarc_record"))}
    info(f"SPF: {'yes' if mail.get('spf_record') else 'MISSING'}   DMARC: "
         f"{(mail.get('dmarc_policy') or 'present') if mail.get('dmarc_record') else 'MISSING'}"
         f"{' (inherited from '+apex+')' if mail.get('dmarc_inherited') else ''}   "
         f"DKIM: {', '.join(mail.get('dkim_selectors_found') or []) or 'no common selector'}")

    # 4) DNS security
    R["dns_security"]=dns_security(d, apex)
    info(f"DNSSEC: {'on' if R['dns_security']['dnssec'] else 'off'}   CAA: {'set' if R['dns_security']['caa'] else 'none'}")

    # 5) third-party services fingerprinted from public DNS
    ns_all=rec.get("NS") or rec.get("NS (parent)") or (reg or {}).get("nameservers") or []
    mx_all=rec.get("MX") or rec.get("MX (parent)") or []
    txt_all=txt_d+[t.replace('" "','') for t in rec.get("TXT (parent)",[])]
    svc=[]
    def add(name,cat,ev):
        if name and not any(x["service"]==name and x["category"]==cat for x in svc):
            svc.append({"service":name,"category":cat,"evidence":ev[:70]})
    add(_match(" ".join(ns_all),_NS_PROVIDERS),"DNS hosting","nameservers: "+", ".join(ns_all[:2]))
    add(_match(" ".join(mx_all),_MX_PROVIDERS),"Email provider","MX: "+", ".join(mx_all[:2]))
    for inc in mail.get("spf_includes",[]): add(_match(inc,_SPF_SERVICES),"Sends email via","SPF include:"+inc)
    for t_ in txt_all: add(_match(t_,_TXT_SERVICES),"Verified SaaS / tool","TXT: "+t_)
    R["services"]=svc
    if svc: ok("services: "+", ".join(sorted({x['service'] for x in svc})))

    # 6) certificate transparency — certs for this host + other hosts under the parent
    data=None
    for attempt in range(2):          # crt.sh is often overloaded: 2 quick tries, then move on
        s,data=jget(f"https://crt.sh/?q=%25.{urllib.parse.quote(apex)}&output=json",timeout=12)
        if isinstance(data,list): break
        if attempt==0: time.sleep(3)
    subs=set(); related=set()
    if isinstance(data,list):
        for row in data:
            for nm in str(row.get("name_value","")).split("\n"):
                nm=nm.strip().lstrip("*.").lower()
                if "@" in nm or not re.fullmatch(r"[a-z0-9.-]+",nm): continue
                if nm==apex or nm.endswith("."+apex): related.add(nm)
                if nm.endswith("."+d): subs.add(nm)
        R["certificates"]=cert_stats(data, d)
        ok(f"certificates naming {d}: {R['certificates'].get('total_certificates',0)}")
    else:
        warn("crt.sh unavailable — certificates & related hosts NOT checked (re-run later)")
        R["certificates"]={"unavailable":True,"note":"The certificate-transparency service (crt.sh) did not answer during the scan, so certificates, sub-sites and related hosts were not checked. Re-run later to include them."}
    related.discard(d)
    # subfinder — passive subdomain enumeration (OSINT sources, no target contact),
    # merged with crt.sh so the host map and counts cover both.
    sf=subfinder_enum(apex)
    if sf:
        R["subfinder_count"]=len(sf)
        for h in sf:
            if h.endswith("."+d) or h==d: subs.add(h)
            if h==apex or h.endswith("."+apex): related.add(h)
        ok(f"subfinder: +{len(sf)} host(s) from passive sources")
    related.discard(d)
    if isinstance(data,list) or sf:   # record counts when either source gave us data
        R["subdomains"]=sorted(subs)
        R["related_hosts"]=sorted(related-subs)
        ok(f"subdomains of {d}: {len(subs)}   other hosts under {apex}: {len(R['related_hosts'])}")

    # 7) host map
    hm=host_map([d]+sorted(subs)+sorted(related-subs))
    R["host_map"]=hm
    dang=[h for h in hm if h["status"].startswith("dangling")]
    ok(f"host map: {sum(1 for h in hm if h['resolves'])}/{len(hm)} names resolve"
       +(f", {len(dang)} possible dangling CNAME(s)" if dang else ""))

    # 8) hosting & exposure per IP (ipapi / RDAP / Shodan InternetDB — all third parties)
    ips=list(dict.fromkeys(rec.get("A",[])))[:4]
    hint=" ".join(rec.get("CNAME",[]))
    infra=[]
    if ips:
        with ThreadPoolExecutor(max_workers=4) as ex: infra=list(ex.map(lambda ip: ip_intel(ip,hint), ips))
    R["infrastructure"]=infra
    for x in infra:
        where=" ".join(filter(None,[x.get("city"),x.get("country")]))
        ok(f"{x['ip']}: {x.get('hosting') or x.get('org') or 'n/a'}{'  ('+where+')' if where else ''}"
           +(f"  ports {','.join(map(str,x['ports']))}" if x.get("ports") else ""))
        if x.get("vulns"): warn(f"{x['ip']} known CVEs: "+", ".join(x['vulns'][:8]))
    for ip in ips[:1]: enrich_shodan(ip, R)   # opt-in
    enrich_vt("domains", d, R)                # opt-in

    # 9) web-archive history
    urls,wa=wayback_analysis(d)
    if urls is not None: R["wayback_urls"]=urls
    if wa: R["wayback_analysis"]=wa
    if wa and wa.get("unavailable"): warn("Internet Archive unavailable — archive history NOT checked (re-run later)")
    else: ok(f"archived URLs: {len(urls)}"+(f"  ({wa['interesting_count']} worth reviewing)" if wa and wa.get("interesting_count") else ""))

    # 10) cloud buckets named after the organisation (probes cloud providers, not the target)
    buckets=bucket_discovery(apex.split(".")[0])
    R["cloud_buckets"]=buckets
    if buckets:
        warn(f"cloud buckets: {len(buckets)}")
        for b in buckets: ok(f"{b['provider']} {'PUBLIC-LISTABLE' if b['public'] else 'exists(private)'}: {b['url']}")
    else: info("cloud buckets: none from common permutations")

    # Optional DNS brute (semi-active via public resolver)
    if R.pop("_brute",False):
        bf=dns_brute(d); R["dns_brute"]=bf
        for x in bf: subs.add(x["host"])
        R["subdomains"]=sorted(subs)
        ok(f"DNS brute: +{len(bf)} resolving hosts (merged into subdomains)")

    _scope_manifest(R, d, subs, rec.get("A",[]))

def m_ip(target, R):
    ip=host_of(target); R["ip"]=ip
    hdr(f"IP intelligence :: {ip}")
    s,rd=jget(f"https://rdap.org/ip/{ip}")
    if rd:
        R["rdap"]={"handle":rd.get("handle"),"name":rd.get("name"),
                   "country":rd.get("country"),"start":rd.get("startAddress"),"end":rd.get("endAddress")}
        ok(f"netblock: {rd.get('startAddress')} - {rd.get('endAddress')}")
        info(f"org/handle: {rd.get('name') or rd.get('handle')}   country: {rd.get('country')}")
    try:
        rev=socket.gethostbyaddr(ip)[0]; R["reverse_dns"]=rev; ok(f"PTR: {rev}")
    except Exception: pass
    s,geo=jget(f"https://ipapi.co/{ip}/json/")
    if geo and not geo.get("error"):
        R["geo"]={k:geo.get(k) for k in ("city","region","country_name","org","asn")}
        info(f"geo: {geo.get('city')}, {geo.get('country_name')} | {geo.get('org')}")
    s,idb=jget(f"https://internetdb.shodan.io/{ip}")
    if idb and isinstance(idb,dict):
        R["internetdb"]={"ports":idb.get("ports",[]),"vulns":idb.get("vulns",[]),
                         "hostnames":idb.get("hostnames",[]),"cpes":idb.get("cpes",[])}
        if idb.get("ports"): ok("open ports: "+", ".join(map(str,idb["ports"])))
        if idb.get("hostnames"): info("hostnames: "+", ".join(idb["hostnames"][:8]))
        if idb.get("vulns"): warn("known CVEs: "+", ".join(idb["vulns"][:10]))
    enrich_shodan(ip, R)                 # opt-in: full Shodan host banners
    enrich_vt("ip_addresses", ip, R)     # opt-in: VirusTotal IP reputation

def m_email(target, R):
    email=target.strip().lower(); R["email"]=email
    local,_,dom=email.partition("@")
    hdr(f"Email intelligence :: {email}")
    mx=doh(dom,"MX"); R["mx"]=mx
    ok(f"domain MX: {'yes - '+mx[0] if mx else 'NONE (undeliverable?)'}")
    h=hashlib.md5(email.encode()).hexdigest()
    s,_=http(f"https://www.gravatar.com/avatar/{h}?d=404",method="GET")
    grav = s==200
    R["gravatar"]={"exists":grav,"url":f"https://www.gravatar.com/avatar/{h}" if grav else None}
    ok(f"Gravatar: {'FOUND -> https://gravatar.com/'+h if grav else 'none'}")
    if key("hibp"):
        enrich_hibp(email, R)            # opt-in: real breach list from HIBP
    else:
        info(f"HIBP breach check needs an API key -> https://haveibeenpwned.com/account/{urllib.parse.quote(email)}")
    info(f"pivot: run  raven run {local}  to hunt the username across platforms")
    R["username_pivot"]=local

SITES=[  # (name, url_template, present_if_status)
 ("GitHub","https://github.com/{u}",200),("GitLab","https://gitlab.com/{u}",200),
 ("Reddit","https://www.reddit.com/user/{u}/about.json",200),("Instagram","https://www.instagram.com/{u}/",200),
 ("Twitter/X","https://nitter.net/{u}",200),("Keybase","https://keybase.io/{u}",200),
 ("Medium","https://medium.com/@{u}",200),("Telegram","https://t.me/{u}",200),
 ("Pinterest","https://www.pinterest.com/{u}/",200),("TikTok","https://www.tiktok.com/@{u}",200),
 ("HackerNews","https://news.ycombinator.com/user?id={u}",200),("Replit","https://replit.com/@{u}",200),
 ("Dev.to","https://dev.to/{u}",200),("GitHubGist","https://gist.github.com/{u}",200),
 ("Steam","https://steamcommunity.com/id/{u}",200),("Twitch","https://m.twitch.tv/{u}",200),
 ("DockerHub","https://hub.docker.com/u/{u}",200),("PyPI","https://pypi.org/user/{u}/",200),
 ("Patreon","https://www.patreon.com/{u}",200),("About.me","https://about.me/{u}",200),
 ("Bitbucket","https://bitbucket.org/{u}/",200),("NPM","https://www.npmjs.com/~{u}",200),
 ("CodePen","https://codepen.io/{u}",200),("Last.fm","https://www.last.fm/user/{u}",200),
 ("Chess.com","https://www.chess.com/member/{u}",200),("Kaggle","https://www.kaggle.com/{u}",200),
 ("HackerOne","https://hackerone.com/{u}",200),("Behance","https://www.behance.net/{u}",200),
 ("Dribbble","https://dribbble.com/{u}",200),("Vimeo","https://vimeo.com/{u}",200),
 ("ProductHunt","https://www.producthunt.com/@{u}",200),("Ko-fi","https://ko-fi.com/{u}",200),
 ("Gumroad","https://{u}.gumroad.com/",200),("SourceForge","https://sourceforge.net/u/{u}/profile/",200),
]
def _check(site,u):
    name,tpl,code=site
    s,_=http(tpl.format(u=u),method="GET",timeout=8)
    return name, tpl.format(u=u), (s==code)

def m_username(target, R):
    u=target.strip(); R["username"]=u
    hdr(f"Username intelligence :: {u}  ({len(SITES)} platforms)")
    found=[]
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs=[ex.submit(_check,s,u) for s in SITES]
        for f in as_completed(futs):
            name,url,present=f.result()
            if present: found.append({"site":name,"url":url}); ok(f"{name}: {url}")
    R["accounts"]=found
    if not found: warn("no confident hits (platforms may rate-limit anonymous checks)")
    else: info(f"{len(found)} probable accounts")
    # GitHub deep intel: profile fields + emails leaked in public commits
    gi=gh_intel(u)
    if gi:
        R["github"]=gi; p=gi["profile"]
        ok(f"GitHub: {p.get('name') or u}  repos={p.get('public_repos')}  followers={p.get('followers')}  -> {gi['url']}")
        for fld in ("company","location","blog","email","twitter_username"):
            if p.get(fld): info(f"  {fld}: {p[fld]}")
        if gi["commit_emails"]:
            warn(f"leaked commit emails ({len(gi['commit_emails'])}):")
            for e in gi["commit_emails"][:10]: dim(f"{e['email']}  ({e['name']})")

def m_phone(target, R):
    p=target.strip(); R["phone"]=p
    hdr(f"Phone intelligence :: {p}")
    digits=re.sub(r"\D","",p)
    cc={"1":"NANP (US/CA)","44":"UK","91":"India","61":"Australia","49":"Germany",
        "33":"France","81":"Japan","86":"China","7":"Russia/KZ","971":"UAE","92":"Pakistan"}
    guess=next((v for k,v in sorted(cc.items(),key=lambda x:-len(x[0])) if digits.startswith(k)),"unknown")
    R["country_guess"]=guess
    ok(f"country guess: {guess}   (digits: {len(digits)})")
    info("deeper parse: pip install phonenumbers  (carrier/line-type/validity)")
    info(f"manual: https://www.google.com/search?q=%22{urllib.parse.quote(p)}%22")

def m_file(target, R):
    R["file"]=target
    hdr(f"File / metadata :: {os.path.basename(target)}")
    # hashes (always, keyless) — identity + VT pivot
    try:
        buf=open(target,"rb").read()
        R["hashes"]={"md5":hashlib.md5(buf).hexdigest(),
                     "sha1":hashlib.sha1(buf).hexdigest(),
                     "sha256":hashlib.sha256(buf).hexdigest()}
        ok(f"sha256: {R['hashes']['sha256']}")
    except Exception as e:
        warn(f"hashing failed: {e}"); R["hashes"]={}
    if have("exiftool"):
        rc,out,_=run(["exiftool",target],timeout=30)
        R["exif"]=out
        print(out[:2000])
    else:
        warn("exiftool not installed -> apt install libimage-exiftool-perl")
        st=os.stat(target)
        info(f"size: {st.st_size} bytes   modified: {time.ctime(st.st_mtime)}")
    sha=R.get("hashes",{}).get("sha256")
    if sha:
        if key("vt"): enrich_vt("files", sha, R)   # opt-in: VT malware verdicts by hash
        else: info(f"VT verdict needs an API key -> https://www.virustotal.com/gui/file/{sha}")

# ----------------------------------------------------------------- scope manifest
def _scope_manifest(R, domain, subs, ips):
    hosts=sorted(set([domain,*subs]))
    R["scope_manifest"]={
        "generated_by":"RAVEN-OSINT","target":domain,
        "allowed_domains":[domain],"hosts":hosts,"ips":list(ips),
        "note":"Feed to REVENANT:  revenant scan https://%s --allowed-domains %s"%(domain,",".join([domain]+sorted(subs)[:20])),
    }

# ----------------------------------------------------------------- output
def _save(target, R):
    R.pop("_brute",None)
    ts=time.strftime("%Y%m%d-%H%M%S")
    safe=re.sub(r"[^a-zA-Z0-9._@-]+","_",target)[:60]
    d=os.path.join(LOOT_DIR,safe,ts); os.makedirs(d,exist_ok=True)
    with open(os.path.join(d,"report.json"),"w",encoding="utf-8") as f: json.dump(R,f,indent=2)
    # markdown
    md=[f"# RAVEN OSINT report - {target}", f"- type: {R.get('type')}", f"- generated: {ts}",""]
    for k,v in R.items():
        if k in ("type",): continue
        md.append(f"## {k}")
        md.append("```json"); md.append(json.dumps(v,indent=2)); md.append("```")
    with open(os.path.join(d,"report.md"),"w",encoding="utf-8") as f: f.write("\n".join(md))
    if "scope_manifest" in R:
        with open(os.path.join(d,"scope-manifest.json"),"w",encoding="utf-8") as f:
            json.dump(R["scope_manifest"],f,indent=2)
    return d

MODULES={"domain":m_domain,"ip":m_ip,"email":m_email,"username":m_username,"phone":m_phone,"file":m_file}
def _osint(target, t, brute=False):
    """Run one OSINT module, persist, return (results, output_dir)."""
    R={"type":t,"target":target,"generated":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())}
    active=[p for p,on in keys_present().items() if on]
    if active: info(f"opt-in enrichment active: {', '.join(active)}")
    R["_brute"]=brute
    MODULES[t](target,R)
    out=_save(target,R)
    return R,out

def cmd_run(args):
    target=args.target
    t=args.type or detect(target)
    print(f"{C.MG}{C.B}  >>  R A V E N  <<  OSINT{C.R}   target={C.B}{target}{C.R}  type={C.B}{t}{C.R}")
    R,out=_osint(target,t,getattr(args,"brute",False))
    print(f"\n{C.GR}{C.B}done.{C.R} report -> {C.B}{out}{C.R}")
    if R.get("scope_manifest"): print(f"  scope manifest -> {out}{os.sep}scope-manifest.json  (REVENANT-ready)")
    if getattr(args,"report",False) or getattr(args,"pdf",False):
        hp=_emit_html(R,out); print(f"  dossier -> {C.B}{hp}{C.R}")
        if getattr(args,"pdf",False): _pdf_or_hint(hp)
    if args.json: print(json.dumps(R,indent=2))

# ----------------------------------------------------------------- catalog
def _load(name):
    p=os.path.join(OSINT_DIR,name)
    try: return json.load(open(p,encoding="utf-8"))
    except Exception: return []
def _aslist(x): return x if isinstance(x,list) else [x]

def cmd_categories(args):
    cats=_load("categories.json"); tools=_load("tools.json")
    from collections import Counter
    cnt=Counter()
    for t in tools:
        for c in _aslist(t.get("category")): cnt[c]+=1
    hdr(f"OSINT categories ({len(cats)})")
    for c in cats:
        print(f"  {C.CY}{c['id']:<22}{C.R} {c['name']}  {C.DIM}({cnt.get(c['id'],0)} tools){C.R}")

def cmd_list(args):
    tools=_load("tools.json")
    if args.category:
        tools=[t for t in tools if args.category in _aslist(t.get("category"))+_aslist(t.get("secondary_categories",[]))]
    hdr(f"Arsenal ({len(tools)} tools"+(f" in '{args.category}'" if args.category else "")+")")
    for t in sorted(tools,key=lambda x:x["name"].lower()):
        key="needs-key" if t.get("requires_api_key") else "free"
        clr=C.YL if t.get("requires_api_key") else C.GR
        print(f"  {C.B}{t['name']:<26}{C.R}{clr}{key:<10}{C.R}{C.DIM}{','.join(_aslist(t.get('category')))}{C.R}")
        print(f"      {t['description'][:96]}")

def cmd_search(args):
    q=args.keyword.lower(); tools=_load("tools.json"); hits=[]
    for t in tools:
        blob=" ".join([t.get("name",""),t.get("description",""),
                       " ".join(_aslist(t.get("category"))),
                       " ".join(t.get("tags",[]))]).lower()
        if q in blob: hits.append(t)
    hdr(f"Search '{args.keyword}' -> {len(hits)} tools")
    for t in hits:
        print(f"  {C.B}{t['name']}{C.R}  {C.DIM}{t.get('repository','')}{C.R}")
        print(f"      {t['description'][:100]}")
        print(f"      install: {str(t.get('installation',''))[:90]}")

def cmd_workflow(args):
    wdir=os.path.join(OSINT_DIR,"workflows")
    files=sorted(f for f in os.listdir(wdir) if f.endswith(".md") and f!="README.md") if os.path.isdir(wdir) else []
    if not args.name:
        hdr("OSINT workflows (methodology playbooks)")
        for f in files: print(f"  {C.CY}{f[:2]}{C.R}  {f[3:-3].replace('_',' ')}")
        print(f"\n  run:  raven workflow <number|name>")
        return
    key=args.name.lower()
    match=[f for f in files if key in f.lower() or f.startswith(key.zfill(2))]
    if not match: warn(f"no workflow matching '{args.name}'"); return
    print(open(os.path.join(wdir,match[0]),encoding="utf-8").read())

def cmd_install(args):
    tools=_load("tools.json")
    t=next((x for x in tools if x["name"].lower()==args.tool.lower()),None)
    if not t:
        cand=[x["name"] for x in tools if args.tool.lower() in x["name"].lower()]
        warn(f"'{args.tool}' not found." + (f" did you mean: {', '.join(cand)}" if cand else "")); return
    hdr(f"Install :: {t['name']}")
    inst=t.get("installation","")
    print(f"  repo:    {t.get('repository','')}")
    print(f"  install: {inst}")
    if t.get("command_example"): print(f"  usage:   {t['command_example'].splitlines()[0]}")
    if args.run:
        if t.get("requires_api_key"): warn("this tool needs an API key after install.")
        info("running installer ...")
        rc,out,err=run(["bash","-lc",inst],timeout=600)
        print(out[-1500:] or err[-1500:])
        print(("OK" if rc==0 else f"exit {rc}"))
    else:
        info("add --run to execute the install command")

def cmd_doctor(args):
    hdr("RAVEN doctor")
    print(f"  python: {sys.version.split()[0]}")
    opt=["whois","dig","curl","exiftool","waymore","subfinder","nuclei","sherlock"]
    for c in opt:
        print(f"  {C.GR+'[ok] ' if have(c) else C.YL+'[--] '}{C.R}{c}")
    for net,url in [("dns.google","https://dns.google/resolve?name=example.com&type=A"),
                    ("crt.sh","https://crt.sh/?q=example.com&output=json"),
                    ("internetdb","https://internetdb.shodan.io/1.1.1.1")]:
        s,_=http(url,timeout=8); print(f"  {C.GR+'[ok] ' if s else C.RD+'[XX] '}{C.R}net: {net}")
    kp=keys_present(); lbl={"shodan":"Shodan (host banners)","hibp":"HIBP (breaches)","vt":"VirusTotal (reputation)"}
    print(f"  {C.DIM}opt-in API keys (keyless by default):{C.R}")
    for prov,on in kp.items():
        print(f"  {C.GR+'[ok] ' if on else C.DIM+'[--] '}{C.R}{lbl[prov]}"
              f"{'' if on else '   '+C.DIM+'export '+KEY_ENV[prov][0]+C.R}")
    cat=_load("tools.json"); print(f"  arsenal: {len(cat)} tools, {len(_load('categories.json'))} categories")

def cmd_scan(args):
    sh=os.path.join(SCRIPT_DIR,"raven.sh")
    if not os.path.exists(sh): warn("raven.sh (active pipeline) not found"); return
    os.execvp("bash",["bash",sh,*args.rest])

# ----------------------------------------------------------------- handoff: RAVEN -> REVENANT
REV_PROFILES=["recon","web-dast","cloud-native","ad-identity","ai-reasoning","full-spectrum"]
def resolve_revenant(args):
    """Find how to invoke REVENANT. Returns an argv list, or None if not present."""
    if getattr(args,"revenant",None): return shlex.split(args.revenant)
    env=os.environ.get("RAVEN_REVENANT_CMD")
    if env: return shlex.split(env)
    if have("revenant"): return ["revenant"]
    home=os.environ.get("REVENANT_HOME")
    repos=([home] if home else [])+["/mnt/d/REVENANT","/opt/REVENANT",os.path.expanduser("~/REVENANT")]
    for r in repos:
        if not r or not os.path.isdir(r): continue
        for exe in (".venv/Scripts/revenant.exe",".venv/bin/revenant"):   # installed venv launcher
            p=os.path.join(r,exe)
            if os.path.exists(p): return [p]
        ep=os.path.join(r,"revenant.py")
        for py in (".venv/Scripts/python.exe",".venv/bin/python"):        # venv python + entrypoint
            pp=os.path.join(r,py)
            if os.path.exists(pp) and os.path.exists(ep): return [pp,ep]
        if os.path.exists(ep): return [sys.executable,ep]                 # bare entrypoint
    return None

def _winpath(p):
    """Translate a WSL /mnt/<d>/... path to a Windows path (for a .exe launcher)."""
    m=re.match(r"^/mnt/([a-zA-Z])/(.*)$",p)
    return f"{m.group(1).upper()}:\\"+m.group(2).replace("/","\\") if m else p

def cmd_hunt(args):
    target=args.target
    t=detect(target)
    if t not in ("domain","ip"):
        warn(f"hunt expects a domain / IP / URL (REVENANT attacks hosts); got type '{t}'."); return
    print(f"{C.MG}{C.B}  >>  R A V E N  ->  R E V E N A N T  <<{C.R}   target={C.B}{target}{C.R}")
    print(f"{C.DIM}  phase 1: passive OSINT (RAVEN sees)   phase 2: active assessment (REVENANT strikes){C.R}")

    # Phase 1 — passive recon, builds the scope manifest
    R,out=_osint(target,t,getattr(args,"brute",False))
    if getattr(args,"report",False) or getattr(args,"pdf",False):
        hp=_emit_html(R,out); info(f"dossier -> {hp}")
        if getattr(args,"pdf",False): _pdf_or_hint(hp)
    sm=R.get("scope_manifest") or {}
    hosts=sm.get("hosts") or [host_of(target)]
    allowed=hosts[:args.max_scope]

    # Phase 2 — assemble the REVENANT command from discovered scope
    rev_target = target if target.startswith(("http://","https://")) or t=="ip" else f"https://{host_of(target)}"
    evidence=os.path.join(out,"revenant-evidence")
    revcmd=resolve_revenant(args)
    base=revcmd or ["revenant"]
    is_win_exe = bool(base) and str(base[0]).lower().endswith(".exe")
    out_arg = _winpath(evidence) if is_win_exe else evidence
    cmd=[*base,"scan",rev_target,"--profile",args.profile,
         "--allowed-domains",",".join(allowed),"--output-dir",out_arg]
    if args.llm_planner: cmd.append("--llm-planner")
    printable=" ".join(shlex.quote(c) for c in cmd)

    hdr("Phase 2 :: REVENANT strike")
    info(f"profile: {C.B}{args.profile}{C.R}   scope: {len(allowed)} host(s) -> {', '.join(allowed[:6])}{' ...' if len(allowed)>6 else ''}")

    if revcmd is None:
        warn("REVENANT not found (looked on PATH, $RAVEN_REVENANT_CMD, $REVENANT_HOME, D:\\REVENANT, ~/REVENANT).")
        info("install it from your repo (pip install -e .), or pass --revenant '<cmd>'. Then run:")
        print(f"\n  {C.B}{printable}{C.R}\n")
        return
    if not args.yes:
        warn("DRY RUN — no active traffic sent. Review the scope above.")
        info("naming/confirming a target asserts you are authorized to test it.")
        info("to launch, re-run with --yes :")
        print(f"\n  {C.B}{printable}{C.R}\n")
        return

    # Authorized launch
    print(f"{C.RD}{C.B}  launching active assessment (authorized via --yes){C.R}")
    print(f"  {C.DIM}{printable}{C.R}")
    try:
        rc=subprocess.call(cmd)
    except KeyboardInterrupt:
        print("\n  aborted."); return
    except OSError as e:
        warn(f"could not exec REVENANT ({e}).")
        if is_win_exe:
            info("that is a Windows build and this shell can't exec Windows .exe (WSL interop off).")
            info("run it on the Windows side, or point --revenant at a native build:")
        print(f"\n  {C.B}{printable}{C.R}\n"); return
    print(f"\n{C.GR}{C.B}REVENANT exit {rc}.{C.R} evidence -> {C.B}{evidence}{C.R}")
    if rc==0: info(f"enrich:  {' '.join(base)} analyze {evidence}{os.sep}report.json")

# ----------------------------------------------------------------- report (HTML dossier)
def _latest_report(arg):
    """Resolve a report.json from: explicit .json / a run dir / a target name / latest overall."""
    if arg:
        if os.path.isfile(arg) and arg.endswith(".json"): return arg
        if os.path.isdir(arg):
            p=os.path.join(arg,"report.json")
            return p if os.path.isfile(p) else None
        safe=re.sub(r"[^a-zA-Z0-9._@-]+","_",arg)[:60]
        cands=glob.glob(os.path.join(LOOT_DIR,safe,"*","report.json"))
    else:
        cands=glob.glob(os.path.join(LOOT_DIR,"*","*","report.json"))
    return max(cands,key=os.path.getmtime) if cands else None

def _e(x): return html.escape("" if x is None else str(x))
def _chips(items,cls="chip"):
    items=[i for i in items if i not in (None,"")]
    if not items: return '<span class="muted">none</span>'
    return "".join(f'<span class="{cls}">{_e(i)}</span>' for i in items)
def _kv(d):
    rows="".join(f"<tr><th>{_e(k)}</th><td>{_e(v) if not isinstance(v,(list,dict)) else _auto(v)}</td></tr>"
                 for k,v in d.items() if v not in (None,"",[],{}))
    return f'<table class="kv">{rows}</table>' if rows else '<span class="muted">n/a</span>'
def _table(rows):
    if not rows: return '<span class="muted">none</span>'
    cols=[]
    for r in rows:
        for k in r:
            if k not in cols: cols.append(k)
    cols=cols[:8]
    head="".join(f"<th>{_e(c)}</th>" for c in cols)
    body=""
    for r in rows[:300]:
        body+="<tr>"+"".join(f"<td>{_auto(r.get(c))}</td>" for c in cols)+"</tr>"
    return f'<table class="grid"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'
def _auto(v):
    if v in (None,"",[],{}): return '<span class="muted">—</span>'
    if isinstance(v,dict): return _kv(v)
    if isinstance(v,list):
        if all(isinstance(i,dict) for i in v): return _table(v)
        return _chips(v)
    s=str(v)
    if s.startswith(("http://","https://")): return f'<a href="{_e(s)}" target="_blank" rel="noopener">{_e(s)}</a>'
    return _e(s)

def _tiles(R):
    ports=set(); cves=set(); vt_mal=0
    idb=R.get("internetdb")
    if isinstance(idb,dict): ports|=set(idb.get("ports",[])); cves|=set(idb.get("vulns",[]))
    for _,h in (R.get("shodan") or {}).items(): ports|=set(h.get("ports",[])); cves|=set(h.get("vulns",[]))
    for _,rep in (R.get("virustotal") or {}).items(): vt_mal+=int(rep.get("malicious",0))+int(rep.get("suspicious",0))
    pub_buckets=sum(1 for b in R.get("cloud_buckets",[]) if b.get("public"))
    priv_buckets=sum(1 for b in R.get("cloud_buckets",[]) if not b.get("public"))
    leaked=len((R.get("github") or {}).get("commit_emails",[]))
    hibp=R.get("hibp") or {}
    es=R.get("email_security") or {}
    infra=R.get("infrastructure") or []
    for x in infra: ports|=set(x.get("ports",[])); cves|=set(x.get("vulns",[]))
    dang=sum(1 for h in (R.get("host_map") or []) if str(h.get("status","")).startswith("dangling"))
    wa=R.get("wayback_analysis") or {}
    mail=R.get("mail") or {}
    T=[]
    def tile(label,val,danger=False):
        tc="tnum" if isinstance(val,int) else "tnum txt"
        T.append(f'<div class="tile {"danger" if danger else ""}"><div class="{tc}">{_e(val)}</div><div class="tlabel">{_e(label)}</div></div>')
    if cves: tile("known CVEs",len(cves),True)
    if dang: tile("possible dangling DNS",dang)          # "possible" -> review, not red
    np_=_nonprod_hosts(R)
    if np_: tile("test / staging sites",len(np_))
    if infra: tile("server IPs",len(infra))
    if ports: tile("open ports",len(ports))
    if R.get("subdomains") is not None: tile("subdomains",len(R["subdomains"]))
    if R.get("related_hosts"): tile("related hosts",len(R["related_hosts"]))
    if R.get("services"): tile("3rd-party services",len({x["service"] for x in R["services"]}))
    if (R.get("certificates") or {}).get("total_certificates"): tile("TLS certificates",R["certificates"]["total_certificates"])
    if R.get("wayback_urls") is not None: tile("archived URLs",len(R["wayback_urls"]))
    if wa.get("interesting_count"): tile("URLs to review",wa["interesting_count"])
    if mail.get("dmarc_record") and mail.get("dmarc_policy")=="none": tile("DMARC","MONITOR ONLY",True)
    if pub_buckets: tile("public buckets",pub_buckets,True)
    if priv_buckets: tile("private buckets",priv_buckets)
    if R.get("accounts") is not None: tile("accounts found",len(R["accounts"]))
    if leaked: tile("leaked emails",leaked,True)
    if hibp.get("breached"): tile("breaches",hibp.get("count",0),True)
    if vt_mal: tile("VT detections",vt_mal,True)
    if es and not es.get("spf"):                           # red only when DMARC isn't backing it up
        tile("SPF","MISSING",mail.get("dmarc_policy") not in ("quarantine","reject"))
    if es and not es.get("dmarc"): tile("DMARC","MISSING",True)
    return f'<div class="tiles">{"".join(T)}</div>' if T else ""

_CARD_ORDER=[
 ("registration","Domain registration"),("rdap","Registration / RDAP"),
 ("infrastructure","Hosting & infrastructure"),("dns","DNS records"),
 ("mail","Email setup & anti-spoofing"),("email_security","Email security"),
 ("dns_security","DNS security (DNSSEC & CAA)"),("services","Third-party services detected"),
 ("certificates","TLS / HTTPS certificates"),("host_map","Host map"),
 ("reverse_dns","Reverse DNS"),("geo","Geolocation"),("mx","Mail exchangers"),
 ("internetdb","Shodan InternetDB"),("shodan","Shodan (full host record)"),
 ("virustotal","VirusTotal reputation"),("subdomains","Subdomains"),
 ("related_hosts","Other hosts under the parent domain"),("dns_brute","DNS brute-force"),
 ("wayback_analysis","Archived URL analysis"),("wayback_urls","Archived URLs (raw sample)"),
 ("cloud_buckets","Cloud storage buckets"),
 ("gravatar","Gravatar"),("hibp","Breaches (Have I Been Pwned)"),
 ("accounts","Accounts across platforms"),("github","GitHub intel"),("username_pivot","Username pivot"),
 ("hashes","File hashes"),("exif","File metadata"),
 ("country_guess","Phone heuristics"),("scope_manifest","REVENANT scope manifest"),
]
def _card_body(key,v,R):
    if key=="registration":
        r=dict(v); dl=_days_until(v.get("expires"))
        if dl is not None: r["expires in"]=f"{dl} days"
        return _kv(r)
    if key=="infrastructure":
        return _table([{"ip":x.get("ip"),"hosted by":x.get("hosting") or x.get("org"),
                        "network / ASN":" ".join(filter(None,[x.get("org"),x.get("asn")])),
                        "location":", ".join(filter(None,[x.get("city"),x.get("region"),x.get("country")])),
                        "reverse DNS":x.get("reverse_dns"),"open ports":x.get("ports"),
                        "known CVEs":x.get("vulns")} for x in v])
    if key=="mail":
        m=v
        rows={"receives email (MX)":"yes" if m.get("receives_mail") else "no MX record on this host",
              "SPF record":m.get("spf_record") or "MISSING",
              "SPF ends with":m.get("spf_all"),
              "SPF authorises":m.get("spf_includes"),
              "SPF DNS lookups":m.get("spf_lookups"),
              "DMARC record":m.get("dmarc_record") or "MISSING",
              "DMARC found at":(m.get("dmarc_found_at","")+(" (inherited from parent domain)" if m.get("dmarc_inherited") else "")) if m.get("dmarc_record") else None,
              "DMARC policy":m.get("dmarc_policy_label"),
              "DMARC coverage":f"{m.get('dmarc_pct')}% of mail" if m.get("dmarc_record") else None,
              "DMARC reports go to":m.get("dmarc_reports_to"),
              "DKIM selectors found":m.get("dkim_selectors_found") or "none of the common selectors"}
        return _kv(rows)+f'<p class="note">{_e(m.get("dkim_note",""))}</p>'
    if key=="dns_security":
        return _kv({"DNSSEC":"enabled" if v.get("dnssec") else "not enabled",
                    "DS records":v.get("ds_records"),
                    "CAA":v.get("caa") or "none — any certificate authority may issue certificates",
                    "CAA found at":v.get("caa_found_at")})
    if key=="services":
        return _table(v)
    if key=="certificates":
        if v.get("unavailable"): return f'<p class="note"><b>{_e(v.get("note",""))}</b></p>'
        top={k:v.get(k) for k in ("total_certificates","first_seen","latest_issued","current_expiry","days_to_expiry","note")}
        out=_kv(top)
        if v.get("issuers"): out+='<div class="sub">issued by</div>'+_kv(v["issuers"])
        if v.get("recent"): out+='<div class="sub">most recent certificates</div>'+_table(v["recent"])
        return out
    if key=="host_map":
        return _table([{"host":h.get("host"),"status":h.get("status"),"resolves to":h.get("ips"),
                        "alias (CNAME)":h.get("cname")} for h in v])
    if key=="related_hosts":
        return _chips(v)
    if key=="wayback_analysis":
        if v.get("unavailable") or not v.get("total_unique_urls"):
            return f'<p class="note"><b>{_e(v.get("note",""))}</b></p>'
        out=_kv({"unique archived URLs":v.get("total_unique_urls"),"first captured":v.get("first_capture"),
                 "last captured":v.get("last_capture"),"URLs worth reviewing":v.get("interesting_count")})
        if v.get("captures_by_year"): out+='<div class="sub">URLs first archived, per year</div>'+_chips([f"{y}: {n}" for y,n in v["captures_by_year"].items()])
        if v.get("file_types"): out+='<div class="sub">file types</div>'+_chips([f"{k}: {n}" for k,n in v["file_types"].items()])
        if v.get("http_status"): out+='<div class="sub">HTTP status when archived</div>'+_chips([f"{k}: {n}" for k,n in v["http_status"].items()])
        if v.get("hosts_seen"): out+='<div class="sub">hostnames seen in the archive</div>'+_chips(v["hosts_seen"])
        if v.get("interesting_urls"):
            out+=('<div class="sub">addresses worth reviewing (login, admin, API, backups, documents …)</div><div class="scroll">'
                  +"".join(f'<div class="url">{_e(u)}</div>' for u in v["interesting_urls"])+'</div>')
        return out
    if key=="accounts":
        return _table([{"site":a.get("site"),"url":a.get("url")} for a in v])
    if key=="subdomains":
        return _chips(sorted(v))
    if key=="cloud_buckets":
        return _table([{"provider":b.get("provider"),
                        "access":"PUBLIC-LISTABLE" if b.get("public") else "exists (private)",
                        "url":b.get("url")} for b in v])
    if key=="hibp":
        if not v.get("breached"): return '<span class="ok">No breaches found for this address.</span>'
        cards="".join(f'<div class="breach"><b>{_e(b.get("name"))}</b> '
                      f'<span class="muted">{_e(b.get("date"))}</span><br>'
                      f'{_chips(b.get("data",[]),"chip sm")}</div>' for b in v.get("breaches",[]))
        return f'<div class="breaches">{cards}</div>'
    if key=="github":
        out=_kv(v.get("profile",{}))
        em=v.get("commit_emails",[])
        if em: out+='<div class="sub">leaked commit emails</div>'+_table(em)
        return out
    if key=="exif":
        return f'<pre>{_e(str(v)[:6000])}</pre>'
    if key=="scope_manifest":
        cmd=v.get("note","")
        return _kv({k:v[k] for k in v if k!="note"})+(f'<div class="sub">REVENANT command</div><pre class="cmd">{_e(cmd)}</pre>' if cmd else "")
    if key=="wayback_urls":
        head=_chips([] ) if not v else f'<div class="scroll">{_chips(v[:200])}</div>'
        more=f'<div class="muted">… {len(v)-200} more in report.json</div>' if len(v)>200 else ""
        return (head+more) if v else '<span class="muted">none</span>'
    return _auto(v)

_SECTION_DESC={
 "registration":"Who registered the domain, through which registrar, and when it was created and expires. For a sub-site, this is looked up on the parent domain.",
 "infrastructure":"Every server address the domain points to: who hosts it, where it is, and which services third-party scanners have previously seen open on it.",
 "mail":"How the domain handles email and whether it is protected against forgery. SPF lists approved senders, DKIM signs messages, and DMARC tells receivers what to do with fakes.",
 "dns_security":"Extra DNS safeguards. DNSSEC signs DNS answers so they can't be faked; CAA limits which companies may issue security certificates for the domain.",
 "services":"Outside companies and tools the organisation uses, identified from public DNS records (email provider, verified SaaS accounts, mail senders).",
 "certificates":"Security (HTTPS) certificates issued for this exact name, from public certificate-transparency logs.",
 "host_map":"Every discovered name and what it points to right now. A name that points to something that no longer answers may be 'dangling' and is worth checking.",
 "related_hosts":"Other sites and systems found under the same parent domain: the organisation's wider internet footprint.",
 "wayback_analysis":"What the Internet Archive has saved from this site over the years, with addresses that look sensitive flagged for review.",
 "wayback_urls":"A raw sample of archived addresses.",
 "rdap":"Who registered this domain, when, and through which company.",
 "dns":"The address records that point this domain to its web and mail servers.",
 "email_security":"Whether the domain is protected against email spoofing (SPF & DMARC). Missing protection lets scammers forge email from this domain.",
 "reverse_dns":"The hostname this IP address reports as its own.",
 "geo":"Roughly where this IP address is located and who operates it.",
 "mx":"The mail servers that receive email for this address.",
 "internetdb":"Internet-facing open doors (ports) and known weaknesses, from a free public scan database.",
 "shodan":"A detailed look at the services running on this address, their software and versions.",
 "virustotal":"Whether security vendors consider this target malicious.",
 "subdomains":"Other sites and systems found under this domain.",
 "dns_brute":"Extra sub-sites discovered by testing common names.",
 "wayback_urls":"Old pages and links from this site saved by web archives.",
 "cloud_buckets":"Cloud storage containers (e.g. Amazon S3) tied to this name — and whether any are publicly readable.",
 "gravatar":"Whether a public profile picture is linked to this email address.",
 "hibp":"Known data breaches that exposed this email address.",
 "accounts":"Public profiles found using this username across popular sites.",
 "github":"Public developer-profile details and any email addresses leaked in code history.",
 "username_pivot":"The username part of this email — worth checking across other sites.",
 "hashes":"Unique fingerprints of this file, used to identify it.",
 "exif":"Hidden metadata stored inside the file (camera, software, GPS, author).",
 "country_guess":"A guess at the phone number's country from its dialing code.",
 "scope_manifest":"The authorized target list RAVEN hands to REVENANT for active testing.",
}

def _summary(R):
    """Plain-English findings, newest-reader-friendly. Returns [(tone, sentence), ...]."""
    t=R.get("type"); out=[]
    ports=set(); cves=set()
    idb=R.get("internetdb")
    if isinstance(idb,dict): ports|=set(idb.get("ports",[])); cves|=set(idb.get("vulns",[]))
    for _,h in (R.get("shodan") or {}).items(): ports|=set(h.get("ports",[])); cves|=set(h.get("vulns",[]))
    infra=R.get("infrastructure") or []
    for x in infra: ports|=set(x.get("ports",[])); cves|=set(x.get("vulns",[]))
    vt_mal=sum(int(r.get("malicious",0))+int(r.get("suspicious",0)) for r in (R.get("virustotal") or {}).values())
    pub=[b for b in R.get("cloud_buckets",[]) if b.get("public")]
    es=R.get("email_security") or {}; hibp=R.get("hibp") or {}
    mail=R.get("mail") or {}
    subs=R.get("subdomains"); accts=R.get("accounts")
    leaked=(R.get("github") or {}).get("commit_emails",[])
    def plur(n): return "" if n==1 else "s"
    if es:
        miss=[x for x in ("SPF","DMARC") if not es.get(x.lower())]
        enforced=mail.get("dmarc_policy") in ("quarantine","reject")
        if miss==["SPF"] and enforced:
            out.append(("warn",f"This host has no SPF record. The DMARC policy ({mail.get('dmarc_policy')}) still applies, so forged mail should go to spam or be blocked, but publishing SPF would close the gap."))
        elif miss: out.append(("risk",f"Email anti-spoofing is incomplete — {' and '.join(miss)} {'is' if len(miss)==1 else 'are'} missing. Someone could send email that looks like it comes from this domain."))
        elif mail.get("dmarc_policy")=="none": out.append(("warn","DMARC is only in monitor mode (p=none): fake emails using this domain are reported, but still delivered."))
        else: out.append(("good","Email anti-spoofing (SPF and DMARC) is in place and enforced."))
    if mail.get("dmarc_inherited"): out.append(("info",f"This host has no DMARC record of its own. It inherits the parent domain's policy ({mail.get('dmarc_found_at')})."))
    q=mail.get("spf_qualifier")
    if q=="+": out.append(("risk","The SPF record ends in +all, which authorises ANY server on the internet to send mail as this domain."))
    elif q=="?": out.append(("warn","The SPF record ends in ?all (neutral), so it does not actually block forged senders."))
    if cves: out.append(("risk",f"{len(cves)} known security weakness{'es' if len(cves)!=1 else ''} {'were' if len(cves)!=1 else 'was'} reported on the internet-facing services. These should be reviewed and patched."))
    if pub: out.append(("risk",f"{len(pub)} cloud storage container{plur(len(pub))} named after this organisation {'is' if len(pub)==1 else 'are'} publicly readable. Ownership isn't confirmed, but if {'it is' if len(pub)==1 else 'they are'} theirs, the contents are exposed to anyone."))
    hm=R.get("host_map") or []
    dang=[h for h in hm if str(h.get("status","")).startswith("dangling")]
    if dang: out.append(("warn",f"{len(dang)} DNS name{plur(len(dang))} point{'s' if len(dang)==1 else ''} to a service that no longer answers (possible 'dangling DNS'). If unclaimed, someone else could take {'it' if len(dang)==1 else 'them'} over."))
    np_=_nonprod_hosts(R)
    if np_: out.append(("warn",f"{len(np_)} test / staging site{plur(len(np_))} {'is' if len(np_)==1 else 'are'} reachable from the public internet ({', '.join(np_[:4])}{' …' if len(np_)>4 else ''}). Non-production sites often run older code with weaker protection."))
    wa=R.get("wayback_analysis") or {}
    if (R.get("certificates") or {}).get("unavailable"): out.append(("info","The certificate-log service (crt.sh) was unavailable during the scan, so sub-sites and related hosts were not checked. Re-run later to include them."))
    if wa.get("unavailable"): out.append(("info","The Internet Archive was unavailable during the scan, so the site's history was not checked. Re-run later to include it."))
    if wa.get("interesting_count"): out.append(("warn",f"{wa['interesting_count']} archived web address{'es' if wa['interesting_count']!=1 else ''} look sensitive (logins, admin pages, APIs, backups or documents). Confirm none of them still expose data."))
    reg=R.get("registration") or {}
    dl=_days_until(reg.get("expires"))
    if dl is not None and dl<60: out.append(("risk" if dl<15 else "warn",f"The domain registration expires in {dl} days. If it lapses, the website and email stop working and the name could be bought by someone else."))
    ce=(R.get("certificates") or {}).get("days_to_expiry")
    if ce is not None and ce<21: out.append(("warn","The newest public HTTPS certificate for this host "+("has expired." if ce<0 else f"expires in {ce} days.")))
    hp=sorted({x.get("hosting") for x in infra if x.get("hosting")})
    if hp:
        cc=sorted({x.get("country") for x in infra if x.get("country")})
        out.append(("info","Hosted on "+", ".join(hp)+(f" ({', '.join(cc)})" if cc else "")+"."))
    svcs=sorted({x["service"] for x in (R.get("services") or [])})
    if svcs: out.append(("info",f"{len(svcs)} third-party service{plur(len(svcs))} identified from public DNS: {', '.join(svcs[:8])}."))
    ds=R.get("dns_security") or {}
    if ds and not ds.get("dnssec"): out.append(("info","DNSSEC is not enabled, so DNS answers for this domain are not cryptographically signed."))
    rh=R.get("related_hosts") or []
    if rh: out.append(("info",f"{len(rh)} other host{plur(len(rh))} found under the parent domain {R.get('apex_domain')}, part of the same organisation's footprint."))
    if ports and ports<= {80,443}:
        out.append(("info","Only the standard web ports (80/443) are open, which is expected for a website."))
        ports=set()
    if vt_mal: out.append(("risk",f"Security vendors flagged this target {vt_mal} time{plur(vt_mal)} as malicious or suspicious."))
    if hibp.get("breached"):
        n=hibp.get("count",0); out.append(("risk",f"This email appears in {n} known data breach{'es' if n!=1 else ''}. Any password used with it should be treated as compromised and changed."))
    elif t=="email" and "hibp" in R:
        out.append(("good","This email was not found in any known data breach."))
    if leaked: out.append(("warn",f"{len(leaked)} email address{'es' if len(leaked)!=1 else ''} leaked through public code history — useful to an attacker for phishing."))
    if ports: out.append(("warn",f"{len(ports)} internet-facing service port{plur(len(ports))} {'is' if len(ports)==1 else 'are'} open and reachable from anywhere."))
    if subs: out.append(("info",f"{len(subs)} related sub-site{plur(len(subs))} {'was' if len(subs)==1 else 'were'} discovered under this domain."))
    if accts: out.append(("info",f"{len(accts)} public profile{plur(len(accts))} use this username across popular sites."))
    if vt_mal==0 and "virustotal" in R and t in ("ip","domain","file"):
        out.append(("good","No security vendor flagged this target as malicious."))
    if not out:
        out.append(("good","Nothing risky stood out in this passive scan — only public, already-available information was gathered."))
    order={"risk":0,"warn":1,"good":2,"info":3}
    return sorted(out,key=lambda x:order.get(x[0],9))

def _recommendations(R):
    """Prioritised, plain-English action list: [{priority, issue, why, fix}]."""
    recs=[]; t=R.get("type")
    def add(p,issue,why,fix): recs.append({"priority":p,"issue":issue,"why":why,"fix":fix})
    d=R.get("domain") or R.get("target"); apex=R.get("apex_domain") or d
    m=R.get("mail") or {}
    if t=="domain":
        if not m.get("dmarc_record"):
            add("High","No DMARC policy","Without DMARC, anyone can send email pretending to be this organisation, and receiving mail servers have no instruction to block it.",
                f'Publish a TXT record at _dmarc.{apex}: "v=DMARC1; p=quarantine; rua=mailto:dmarc-reports@{apex}". Start with p=none for 2–4 weeks to review the reports, then move to quarantine and finally reject.')
        elif m.get("dmarc_policy")=="none":
            add("Medium","DMARC is monitor-only (p=none)","Forged email is reported but still lands in inboxes.","After reviewing DMARC reports, change the policy to p=quarantine, then p=reject.")
        if not m.get("spf_record"):
            add("High" if (m.get("receives_mail") or d==apex) else "Medium","No SPF record",
                f"Receiving mail servers cannot tell which servers are allowed to send email as {d}.",
                f'If {d} never sends email, publish the TXT record "v=spf1 -all" on it. If it does, list the real senders, e.g. "v=spf1 include:_spf.google.com -all".')
        else:
            q=m.get("spf_qualifier")
            if q=="+": add("High","SPF allows anyone (+all)","The record authorises every server on the internet to send as this domain.",'Replace "+all" with "-all" after listing the legitimate senders.')
            elif q=="?": add("Medium","SPF is neutral (?all)","A neutral SPF result gives no protection against forged senders.",'Change "?all" to "~all", or preferably "-all".')
            elif q=="~": add("Low","SPF uses soft-fail (~all)","Soft-fail marks forged mail as suspicious, but on its own rarely blocks it.",'Once every legitimate sender is listed, tighten it to "-all".')
            if (m.get("spf_lookups") or 0)>10: add("Medium","SPF exceeds 10 DNS lookups","Records over the limit fail validation, so SPF can silently stop working.","Reduce or flatten the includes to 10 lookups or fewer.")
        if m.get("receives_mail") and not m.get("dkim_selectors_found"):
            add("Low","DKIM not confirmed","DKIM digitally signs outgoing mail. It could not be confirmed under the common selector names.","Check the email provider's admin console and make sure DKIM signing is switched on for this domain.")
        dang=[h["host"] for h in (R.get("host_map") or []) if str(h.get("status","")).startswith("dangling")]
        if dang: add("High","Possible dangling DNS records","A name that points to a deleted cloud resource can be claimed by an attacker, who could then publish content under your domain (subdomain takeover).",
                     f"Verify, then remove or repoint: {', '.join(dang[:6])}{' …' if len(dang)>6 else ''}")
        np_=_nonprod_hosts(R)
        if np_: add("Medium","Test / staging sites exposed to the internet",
                    f"{', '.join(np_[:5])}{' …' if len(np_)>5 else ''} can be reached by anyone. Non-production systems are often less patched and sometimes hold copies of real data.",
                    "Put them behind a login, VPN or IP allow-list, or take them offline when they aren't in use.")
        ports=set(); cves=set()
        for x in R.get("infrastructure") or []: ports|=set(x.get("ports",[])); cves|=set(x.get("vulns",[]))
        if cves: add("High","Known vulnerabilities on exposed services",f"{len(cves)} published CVE(s) were linked to this host by third-party scans.","Confirm the software versions with the system owner, then patch or upgrade, and restrict access where possible.")
        extra=sorted(p for p in ports if p not in (80,443))
        if extra: add("Medium","Non-web ports exposed",f"Ports {', '.join(map(str,extra[:10]))} are reachable from the internet. Each one is a possible way in.","Close the ports that don't need to be public, or limit them to a VPN or allow-list.")
        wa=R.get("wayback_analysis") or {}
        if wa.get("interesting_count"): add("Medium","Sensitive-looking archived URLs",f"{wa['interesting_count']} historic addresses refer to logins, admin panels, APIs, backups or documents. Old endpoints are sometimes still live.",
                                             "Review the list under 'Archived URL analysis'. Make sure retired pages return 404 and nothing sensitive can still be downloaded.")
        reg=R.get("registration") or {}; dl=_days_until(reg.get("expires"))
        if dl is not None and dl<60: add("High","Domain registration expiring soon",f"The registration expires in {dl} days.","Renew now and turn on auto-renew at the registrar.")
        ce=(R.get("certificates") or {}).get("days_to_expiry")
        if ce is not None and ce<21: add("Medium","HTTPS certificate renewal","The newest public certificate for this host "+("has expired." if ce<0 else f"expires in {ce} days."),"Confirm that automatic certificate renewal is working.")
        ds=R.get("dns_security") or {}
        if ds and not ds.get("caa"): add("Low","No CAA record","Any certificate authority may issue HTTPS certificates for this domain.",f'Add a CAA record on {apex}, e.g. 0 issue "letsencrypt.org", listing only the authorities you actually use.')
        if ds and not ds.get("dnssec"): add("Low","DNSSEC not enabled","DNS answers are unsigned, so in some network attacks they can be forged.","Enable DNSSEC at the DNS provider and publish the DS record at the registrar.")
    pub=[b for b in R.get("cloud_buckets",[]) if b.get("public")]
    if pub: add("High","Publicly readable cloud storage",f"{len(pub)} storage container(s) using the organisation's name can be listed by anyone. They may or may not belong to the organisation.",
                "Confirm ownership. If they are yours, turn off public listing/reading and review what was exposed.")
    if (R.get("hibp") or {}).get("breached"): add("High","Email found in data breaches","Passwords used with this address may be known to criminals.","Change the password everywhere it was used, and turn on multi-factor authentication.")
    if (R.get("github") or {}).get("commit_emails"): add("Medium","Emails leaked in public code history","Attackers harvest these for phishing and password-guessing.","Use GitHub's no-reply email for commits and warn the people listed.")
    if sum(int(r.get("malicious",0)) for r in (R.get("virustotal") or {}).values()):
        add("High","Flagged as malicious by security vendors","Browsers, mail filters and customers may block or distrust it.","Investigate for compromise, clean up, then request a review from the vendors.")
    if not recs: add("Low","No action required","Nothing in this passive scan needs fixing.","Re-run RAVEN periodically to catch changes.")
    return sorted(recs,key=lambda r:{"High":0,"Medium":1,"Low":2}[r["priority"]])

def _reco_html(recs):
    rows="".join(f'<tr><td><span class="pri p-{r["priority"].lower()}">{_e(r["priority"])}</span></td>'
                 f'<td><b>{_e(r["issue"])}</b><div class="why">{_e(r["why"])}</div></td>'
                 f'<td>{_e(r["fix"])}</td></tr>' for r in recs)
    return ('<table class="reco"><thead><tr><th>Priority</th><th>What &amp; why it matters</th>'
            f'<th>How to fix it</th></tr></thead><tbody>{rows}</tbody></table>')

_SOURCES={"registration":("RDAP / WHOIS","domain registry records"),
          "dns":("Google Public DNS (DNS-over-HTTPS)","DNS, SPF, DMARC, DKIM, DNSSEC and CAA records"),
          "certificates":("crt.sh","public certificate-transparency logs"),
          "infrastructure":("ipapi.co, RDAP, Shodan InternetDB","IP ownership, location, previously-seen ports and CVEs"),
          "wayback_analysis":("Internet Archive (Wayback Machine)","historic copies of the site"),
          "cloud_buckets":("AWS S3, Google Cloud Storage, Azure Blob","checks for storage named after the organisation"),
          "rdap":("RDAP","registry records"),"internetdb":("Shodan InternetDB","previously-seen ports and CVEs"),
          "geo":("ipapi.co","IP location"),"mx":("Google Public DNS","mail records"),
          "gravatar":("Gravatar","public avatar lookup"),"hibp":("Have I Been Pwned","breach records"),
          "accounts":("34 public platforms","profile-page existence checks"),"github":("GitHub public API","profile and public events"),
          "shodan":("Shodan API","full host record (API key)"),"virustotal":("VirusTotal API","vendor verdicts (API key)"),
          "hashes":("local","file fingerprints computed on this machine"),"exif":("exiftool (local)","embedded file metadata")}
def _methodology(R):
    rows=[{"source":s,"used for":u} for k,(s,u) in _SOURCES.items() if R.get(k) not in (None,"",[],{})]
    touched="none. Every lookup went to public third-party databases, not to the target's own servers."
    if R.get("type") in ("username","email"): touched="profile pages on public platforms and public APIs. The subject's own systems were not contacted."
    out=_kv({"generated (UTC)":R.get("generated"),"target":R.get("target"),"target type":R.get("type"),
             "requests sent to the target's servers":touched})
    out+='<div class="sub">sources consulted</div>'+_table(rows)
    out+=('<div class="sub">limitations</div><ul class="lim">'
          '<li>This is a passive, outside-in review. It is <b>not</b> a penetration test and does not prove a system is secure.</li>'
          '<li>Open ports and CVEs come from third-party scan databases and may be out of date. Confirm them with the system owner.</li>'
          '<li>Cloud-storage results are matched by name only. A match does not prove ownership.</li>'
          '<li>No finding is not the same as no risk. It only means nothing was visible from public sources at the time of the scan.</li></ul>')
    return out

def _verdict(R):
    """One-glance takeaway from the plain-English findings. (tone, mark, headline, sub)."""
    tones=[tone for tone,_ in _summary(R)]
    risks=tones.count("risk"); warns=tones.count("warn")
    if risks:
        sub=f"{risks} issue{'' if risks==1 else 's'} to fix"
        if warns: sub+=f", {warns} to review"
        return ("risk","!","Needs attention",sub)
    if warns:
        return ("warn","?","Worth a look",f"{warns} thing{'' if warns==1 else 's'} to review")
    return ("good","✓","Looks clean","Nothing risky surfaced in this passive scan")

def _render_html(R):
    t=R.get("type","?"); target=R.get("target","?"); gen=R.get("generated","")
    wa=R.get("wayback_analysis")      # re-apply the current matcher so older saved runs benefit too
    if isinstance(wa,dict) and R.get("wayback_urls"):
        sens=[u for u in R["wayback_urls"] if _sensitive(u)]
        wa["interesting_count"]=len(sens); wa["interesting_urls"]=sens[:80]
    cards=""
    rendered=set()
    for key,title in _CARD_ORDER:
        if key=="email_security" and "mail" in R: rendered.add(key); continue   # superseded by the mail card
        if key in R and R[key] not in (None,"",[],{}):
            d=_SECTION_DESC.get(key,"")
            dh=f'<p class="desc">{_e(d)}</p>' if d else ""
            cards+=f'<section class="card"><h2>{_e(title)}</h2>{dh}{_card_body(key,R[key],R)}</section>'
            rendered.add(key)
    skip={"type","target","generated","domain","apex_domain","ip","email","username","phone","file"}|rendered
    extra={k:v for k,v in R.items() if k not in skip and not k.startswith("_") and v not in (None,"",[],{})}
    if extra:
        cards+=('<section class="card"><h2>Other</h2>'
                '<p class="desc">Additional data points gathered during the scan.</p>'
                f'{_kv(extra)}</section>')
    try: raven_art=open(os.path.join(OSINT_DIR,"banner.txt"),encoding="utf-8").read().rstrip("\n")
    except Exception: raven_art=""
    srows="".join(f'<li class="s-{tone}">{_e(text)}</li>' for tone,text in _summary(R))
    summary=('<section class="card summary"><h2>In plain English</h2>'
             '<p class="desc">A quick, non-technical read of what this scan turned up — '
             'only public, already-available information was used.</p>'
             f'<ul class="sum">{srows}</ul></section>')
    vt_,vm,vh,vs=_verdict(R)
    verdict=(f'<div class="verdict v-{vt_}"><div class="vmark">{_e(vm)}</div>'
             f'<div><div class="vhead">{_e(vh)}</div><div class="vsub">{_e(vs)}</div></div></div>')
    tiles=_tiles(R)
    tilestrip=f'<h3 class="strip">By the numbers</h3>{tiles}' if tiles else ""
    reco=('<section class="card"><h2>What to do next</h2>'
          '<p class="desc">Prioritised actions for whoever owns this asset. Fix the High items first; each one says why it matters and how to fix it.</p>'
          f'{_reco_html(_recommendations(R))}</section>')
    method=('<section class="card"><h2>How this report was made</h2>'
            '<p class="desc">Where every finding came from, and what this report can and cannot tell you.</p>'
            f'{_methodology(R)}</section>')
    apex=R.get("apex_domain")
    extra_badges=(f'<span>parent: {_e(apex)}</span>' if apex and apex!=R.get("domain") else "")+'<span>passive · no contact with target</span>'
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RAVEN dossier — {_e(target)}</title>
<style>
:root{{--paper:#f4f1ec;--card:#ffffff;--ink:#15120f;--red:#d6202a;--redd:#a0151d;--mut:#574f45;--good:#1a7f3c;--warn:#b26b00}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--paper);color:var(--ink);font:15px/1.6 "Helvetica Neue",Arial,sans-serif}}
.wrap{{max-width:1020px;margin:0 auto;padding:28px 20px 90px}}
.mast{{display:flex;gap:26px;align-items:center;flex-wrap:wrap;background:var(--ink);border:3px solid var(--ink);box-shadow:9px 9px 0 var(--red);padding:22px 24px;color:#fff}}
.mast pre.logo{{margin:0;padding:0;background:transparent;border:0;box-shadow:none;overflow:visible;color:var(--red);font-family:ui-monospace,Consolas,monospace;font-size:8px;line-height:8px;font-weight:700;white-space:pre;flex:0 0 auto}}
.mhead{{flex:1 1 280px;min-width:240px}}
.mark{{font-weight:800;letter-spacing:.2em;font-size:12px;color:#fff;opacity:.85;text-transform:uppercase}}
.mhead h1{{font-size:38px;line-height:1.03;margin:8px 0 14px;font-weight:800;letter-spacing:-.02em;word-break:break-all;color:#fff}}
.badges{{display:flex;flex-wrap:wrap;gap:8px}}
.badges span{{border:2px solid rgba(255,255,255,.35);padding:4px 10px;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:#fff}}
.badges .type{{background:var(--red);border-color:var(--red)}}
.verdict{{display:flex;align-items:center;gap:18px;border:3px solid var(--ink);padding:16px 20px;margin:22px 0 0;box-shadow:8px 8px 0 var(--ink);font-weight:800}}
.v-risk{{background:var(--red);color:#fff}}
.v-warn{{background:#f4b400;color:var(--ink)}}
.v-good{{background:var(--good);color:#fff}}
.vmark{{font-size:28px;width:46px;height:46px;border:3px solid currentColor;display:flex;align-items:center;justify-content:center;flex:0 0 auto}}
.vhead{{font-size:22px;letter-spacing:-.01em;line-height:1.1}}
.vsub{{font-size:13px;font-weight:600;opacity:.92;margin-top:3px;text-transform:none;letter-spacing:0}}
.strip{{font-size:12px;font-weight:800;text-transform:uppercase;letter-spacing:.14em;color:var(--mut);margin:30px 0 2px}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:14px;margin:10px 0 4px}}
.tile{{border:3px solid var(--ink);background:var(--card);padding:15px 14px;box-shadow:6px 6px 0 var(--ink)}}
.tile.danger{{background:var(--red);color:#fff}}
.tnum{{font-size:32px;font-weight:800;line-height:1;letter-spacing:-.03em}}
.tnum.txt{{font-size:19px;letter-spacing:0;line-height:1.1;word-break:break-word}}
.tlabel{{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;margin-top:8px}}
.card{{border:3px solid var(--ink);background:var(--card);padding:0 20px 20px;margin:22px 0;box-shadow:7px 7px 0 var(--ink)}}
.card.summary{{box-shadow:9px 9px 0 var(--red)}}
.card h2{{font-size:14px;font-weight:800;text-transform:uppercase;letter-spacing:.09em;margin:0 -20px 16px;padding:12px 20px;background:var(--red);color:#fff;display:flex;align-items:center;gap:10px}}
.card h2::before{{content:"";width:13px;height:13px;background:#fff;display:inline-block;flex:0 0 auto}}
.desc{{color:var(--mut);font-size:13.5px;line-height:1.55;margin:4px 0 14px;padding:2px 0 2px 12px;border-left:4px solid var(--red)}}
.sum{{list-style:none;margin:4px 0 2px;padding:0}}
.sum li{{border:2px solid var(--ink);border-left-width:10px;padding:11px 14px;margin:10px 0;font-size:14.5px;line-height:1.5;background:#fff;box-shadow:3px 3px 0 var(--ink)}}
.sum li::before{{font-weight:800;margin-right:9px;letter-spacing:.04em;font-size:12px}}
.s-risk{{border-left-color:var(--red)}} .s-risk::before{{content:"RISK";color:var(--red)}}
.s-warn{{border-left-color:var(--warn)}} .s-warn::before{{content:"CHECK";color:var(--warn)}}
.s-good{{border-left-color:var(--good)}} .s-good::before{{content:"OK";color:var(--good)}}
.s-info{{border-left-color:var(--ink)}} .s-info::before{{content:"INFO";color:var(--ink)}}
.sub{{font-weight:800;text-transform:uppercase;font-size:11px;letter-spacing:.1em;margin:18px 0 8px;border-bottom:2px solid var(--ink);padding-bottom:4px;display:inline-block}}
table{{border-collapse:collapse;width:100%}}
table.kv th{{text-align:left;color:var(--mut);font-weight:700;padding:5px 16px 5px 0;vertical-align:top;white-space:nowrap;width:1%;text-transform:uppercase;font-size:11px;letter-spacing:.04em}}
table.kv td{{padding:5px 0;word-break:break-word;font-family:ui-monospace,Consolas,monospace;font-size:13px}}
table.grid{{font-size:13px;font-family:ui-monospace,Consolas,monospace}}
table.grid th{{text-align:left;font-weight:800;border-bottom:3px solid var(--ink);padding:7px 12px 7px 0;text-transform:uppercase;font-size:11px;letter-spacing:.04em;font-family:"Helvetica Neue",Arial,sans-serif}}
table.grid td{{padding:7px 12px 7px 0;border-bottom:1px solid #e7e0d4;vertical-align:top;word-break:break-word}}
.chip{{display:inline-block;background:#fff;border:2px solid var(--ink);padding:3px 9px;margin:4px 6px 0 0;font-size:12px;font-weight:600;box-shadow:2px 2px 0 var(--ink);font-family:ui-monospace,Consolas,monospace}}
.chip.sm{{font-size:11px;box-shadow:none;color:#444}}
.scroll{{max-height:260px;overflow:auto;border:3px solid var(--ink);padding:10px;background:#fff}}
.breach{{border:3px solid var(--ink);border-left:10px solid var(--red);padding:10px 12px;margin:10px 0;background:#fff;box-shadow:4px 4px 0 var(--ink)}}
a{{color:var(--redd);font-weight:700;text-decoration:none;border-bottom:2px solid var(--redd)}} a:hover{{background:#fbe3e4;border-color:var(--red)}}
pre{{background:#fff;border:3px solid var(--ink);padding:12px;overflow:auto;font-size:12.5px;box-shadow:4px 4px 0 var(--ink)}}
pre.cmd{{background:var(--ink);color:#f4f1ec;border-left:10px solid var(--red);white-space:pre-wrap;word-break:break-all}}
.muted{{color:var(--mut)}} .ok{{color:var(--good);font-weight:700}}
footer{{margin-top:36px;background:var(--ink);color:var(--paper);font-size:11.5px;font-weight:600;padding:16px;letter-spacing:.03em;line-height:1.6;border-left:10px solid var(--red)}}
table.reco{{font-size:13.5px;line-height:1.5}}
table.reco th{{text-align:left;font-weight:800;border-bottom:3px solid var(--ink);padding:8px 12px 8px 0;text-transform:uppercase;font-size:11px;letter-spacing:.05em}}
table.reco td{{padding:11px 14px 11px 0;border-bottom:1px solid #e7e0d4;vertical-align:top}}
table.reco td:first-child{{width:1%;white-space:nowrap}}
table.reco td:last-child{{width:42%}}
.why{{color:var(--mut);margin-top:4px}}
.pri{{display:inline-block;font-weight:800;font-size:11px;text-transform:uppercase;letter-spacing:.06em;padding:4px 9px;border:2px solid var(--ink)}}
.p-high{{background:var(--red);color:#fff;border-color:var(--red)}}
.p-medium{{background:#f4b400;color:var(--ink)}}
.p-low{{background:#fff;color:var(--ink)}}
.url{{font-family:ui-monospace,Consolas,monospace;font-size:12px;padding:3px 0;border-bottom:1px solid #eee;word-break:break-all}}
.note{{color:var(--mut);font-size:12.5px;margin:10px 0 0}}
ul.lim{{margin:6px 0 0;padding-left:20px;font-size:13.5px;line-height:1.55}} ul.lim li{{margin:4px 0}}
@page{{size:A4;margin:12mm}}
@media print{{
  html,body{{background:#fff}}
  .wrap{{max-width:none;padding:0}}
  .scroll{{max-height:none;overflow:visible}}
  *{{-webkit-print-color-adjust:exact !important;print-color-adjust:exact !important}}
  .mast,.verdict,.tile,.sum li,.breach,tr,.pri,table.kv tr{{break-inside:avoid}}
  .card{{break-inside:auto}}
  .card h2,.desc,.strip,.sub{{break-after:avoid}}
  a{{color:var(--redd);border:0}}
}}
</style></head><body><div class="wrap">
<div class="mast">
<pre class="logo">{_e(raven_art)}</pre>
<div class="mhead">
<div class="mark">R A V E N · passive OSINT dossier</div>
<h1>{_e(target)}</h1>
<div class="badges"><span class="type">{_e(t)}</span><span>generated {_e(gen)}</span>{extra_badges}</div>
</div>
</div>
{verdict}
{summary}
{tilestrip}
{reco}
{cards}
{method}
<footer>RAVEN — passive OSINT engine · "RAVEN sees, REVENANT strikes" · this report contains only passively-gathered, publicly-available data.</footer>
</div></body></html>"""

def _open_file(path):
    """Best-effort open in the default browser; degrade quietly if the shell can't."""
    win=_winpath(path)
    for argv in (["xdg-open",path],["explorer.exe",win],["cmd.exe","/c","start","",win],["open",path]):
        try:
            if subprocess.call(argv,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)==0: return True
        except OSError: continue
    return False

def _emit_html(R, out):
    """Render the HTML dossier for an in-memory result into <out>/report.html."""
    p=os.path.join(out,"report.html")
    with open(p,"w",encoding="utf-8") as f: f.write(_render_html(R))
    return p

# PDF = the HTML printed by a real browser engine, so it looks IDENTICAL to the HTML.
_CHROME_BINS=["chromium","chromium-browser","google-chrome","google-chrome-stable",
              "chrome","brave-browser","microsoft-edge","microsoft-edge-stable"]
_CHROME_PATHS=["/usr/bin/chromium","/usr/bin/chromium-browser","/snap/bin/chromium",
               "/usr/bin/google-chrome","/usr/bin/google-chrome-stable",
               "/usr/bin/microsoft-edge","/usr/bin/brave-browser"]
def _find_chrome():
    for b in _CHROME_BINS:
        if have(b): return b
    for p in _CHROME_PATHS:
        if os.path.exists(p): return p
    return None

def _emit_pdf(html_path):
    """Print report.html to report.pdf via headless Chromium (identical rendering).
    Returns (pdf_path, None) on success, or (None, reason)."""
    chrome=_find_chrome()
    if not chrome: return None,"no-chrome"
    pdf=os.path.splitext(html_path)[0]+".pdf"
    url="file://"+urllib.parse.quote(os.path.abspath(html_path))
    base=[chrome,"--headless=new","--disable-gpu","--no-sandbox","--no-pdf-header-footer",
          "--run-all-compositor-stages-before-draw","--virtual-time-budget=3000"]
    for variant in (base, [chrome,"--headless","--disable-gpu","--no-sandbox","--print-to-pdf-no-header"]):
        try: os.path.exists(pdf) and os.remove(pdf)
        except OSError: pass
        rc,out,err=run(variant+[f"--print-to-pdf={pdf}",url],timeout=120)
        if os.path.exists(pdf) and os.path.getsize(pdf)>0: return pdf,None
    return None,((err or out or "render failed").strip()[:200] or "render failed")

def _pdf_or_hint(html_path):
    """Build the PDF, or tell the user the always-exact manual route."""
    pp,err=_emit_pdf(html_path)
    if pp: ok(f"pdf      -> {pp}"); return pp
    if err=="no-chrome":
        warn("no Chrome/Chromium found, so RAVEN can't auto-build the PDF here.")
    else:
        warn(f"PDF engine failed ({err}).")
    info("for a PDF that looks EXACTLY like the HTML: open it in Chrome/Edge,")
    info("  press Ctrl+P -> Save as PDF, and turn ON 'Background graphics'.")
    info(f"  file: {_winpath(html_path)}")
    if err=="no-chrome": info("or install an engine in Kali:  sudo apt install chromium")
    return None

def cmd_report(args):
    rp=_latest_report(args.target)
    if not rp:
        warn(f"no RAVEN report found for {args.target or 'any target'} under {LOOT_DIR}")
        info("run one first, e.g.  raven run example.com"); return
    try:
        R=json.load(open(rp,encoding="utf-8"))
    except Exception as e:
        warn(f"could not read {rp}: {e}"); return
    out=os.path.join(os.path.dirname(rp),"report.html")
    with open(out,"w",encoding="utf-8") as f: f.write(_render_html(R))
    hdr("RAVEN report")
    ok(f"dossier  -> {out}")
    info(f"source: {rp}   (target={R.get('target')}, type={R.get('type')})")
    pdf=None
    if getattr(args,"pdf",False): pdf=_pdf_or_hint(out)
    if getattr(args,"open",False):
        tgt=pdf or out
        if _open_file(tgt): info("opened in default app")
        else: info(f"open it manually -> {_winpath(tgt)}")

# ----------------------------------------------------------------- cli
def main():
    print_banner()
    p=argparse.ArgumentParser(prog="raven",description="RAVEN - OSINT engine (passive recon, one command)")
    sub=p.add_subparsers(dest="cmd")
    r=sub.add_parser("run",help="run OSINT on a target"); r.add_argument("target"); r.add_argument("--type",choices=list(MODULES)); r.add_argument("--json",action="store_true"); r.add_argument("--brute",action="store_true",help="also brute common subdomains (semi-active)"); r.add_argument("--report",action="store_true",help="also write an HTML dossier (report.html)"); r.add_argument("--pdf",action="store_true",help="also write an exact PDF of the dossier (needs Chrome/Chromium)"); r.set_defaults(fn=cmd_run)
    c=sub.add_parser("list",help="list the arsenal"); c.add_argument("category",nargs="?"); c.set_defaults(fn=cmd_list)
    s=sub.add_parser("search",help="search the arsenal"); s.add_argument("keyword"); s.set_defaults(fn=cmd_search)
    sub.add_parser("categories",help="list categories").set_defaults(fn=cmd_categories)
    w=sub.add_parser("workflow",help="print a methodology workflow"); w.add_argument("name",nargs="?"); w.set_defaults(fn=cmd_workflow)
    i=sub.add_parser("install",help="install a cataloged tool"); i.add_argument("tool"); i.add_argument("--run",action="store_true"); i.set_defaults(fn=cmd_install)
    sub.add_parser("doctor",help="environment check").set_defaults(fn=cmd_doctor)
    rp=sub.add_parser("report",help="render an HTML dossier from a saved run")
    rp.add_argument("target",nargs="?",help="target name, a run dir, a report.json, or empty for the latest run")
    rp.add_argument("--pdf",action="store_true",help="also export an exact PDF (needs Chrome/Chromium)")
    rp.add_argument("--open",action="store_true",help="open the dossier (PDF if built, else HTML)")
    rp.set_defaults(fn=cmd_report)
    sc=sub.add_parser("scan",help="active pipeline (raven.sh) passthrough"); sc.add_argument("rest",nargs=argparse.REMAINDER); sc.set_defaults(fn=cmd_scan)
    h=sub.add_parser("hunt",help="OSINT a target, then hand the scope to REVENANT (gated)")
    h.add_argument("target"); h.add_argument("--profile",choices=REV_PROFILES,default="recon")
    h.add_argument("--yes",action="store_true",help="authorize + launch the active REVENANT phase")
    h.add_argument("--revenant",help="explicit REVENANT command, e.g. 'python /opt/REVENANT/revenant.py'")
    h.add_argument("--llm-planner",dest="llm_planner",action="store_true",help="add REVENANT's in-swarm LLM planner")
    h.add_argument("--brute",action="store_true",help="brute common subdomains during OSINT")
    h.add_argument("--report",action="store_true",help="also write an HTML dossier of the OSINT phase")
    h.add_argument("--pdf",action="store_true",help="also export an exact PDF of the dossier (needs Chrome/Chromium)")
    h.add_argument("--max-scope",dest="max_scope",type=int,default=25,help="cap hosts passed as --allowed-domains")
    h.set_defaults(fn=cmd_hunt)

    argv=sys.argv[1:]
    if not argv: p.print_help(); return
    # bare target shortcut:  raven example.com
    if argv[0] not in {"run","list","search","categories","workflow","install","doctor","scan","hunt","report","-h","--help"}:
        argv=["run"]+argv
    args=p.parse_args(argv)
    if not hasattr(args,"fn"): p.print_help(); return
    try: args.fn(args)
    except KeyboardInterrupt: print("\naborted.")

if __name__=="__main__":
    main()
