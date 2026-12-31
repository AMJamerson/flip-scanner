#!/usr/bin/env python3
"""
Flip scanner: finds underpriced eBay UK listings for items you watch and works out
what you can afford to pay (the walk-away price) after fees and postage.

It uses eBay's official Browse API. That API cannot return sold prices (the sold-price API is
restricted), so YOU set a reference sold price for each watched item, taken from an eBay
"sold listings" search or Terapeak. The scanner never buys anything; it alerts you.

SETUP (about 15 minutes)
 1. Create a free account at developer.ebay.com and create a Production keyset.
    eBay may ask you to confirm how you handle its account-deletion notifications, or to
    request an exemption, before Production keys work.
 2. Put the keys in environment variables (never in the config file):
      export EBAY_CLIENT_ID="your App ID"
      export EBAY_CLIENT_SECRET="your Cert ID"
 3. python3 flip_scanner.py --demo      (offline: shows what the output looks like)
 4. python3 flip_scanner.py --init      (writes config.json; edit it)
 5. python3 flip_scanner.py --once      (one live scan)  or  --loop 10  (every 10 minutes)
 6. Phone alerts (free): install the ntfy app, subscribe to a long random topic name,
    and put that name in config.json as "ntfy_topic" (or set the NTFY_TOPIC variable).
 7. To run without your computer, see scan.yml: a free GitHub Actions schedule that scans
    every few minutes and alerts your phone. Keys, topic and postcode go in GitHub secrets.

Needs Python 3.8+ and nothing else. Run it on a laptop, a Raspberry Pi or a cheap server.
"""
import argparse, base64, csv, json, math, os, re, sqlite3, sys, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    UK = ZoneInfo("Europe/London")
except Exception:
    UK = timezone.utc

API = "https://api.ebay.com"
HERE = os.path.dirname(os.path.abspath(__file__))

EXAMPLE_CONFIG = {
    "postcode": "",
    "radius_miles": 25,
    "ntfy_topic": "",
    "min_roi": 30,
    "min_profit": 8,
    "sell_fee_pct": 12.9,
    "sell_fixed_fee": 0.40,
    "sell_postage": 4.0,
    "assume_postage_in": 3.5,
    "ending_within_hours": 12,
    "max_alerts_per_run": 5,
    "watchlist": [
        {"name": "Nike Air Max 1", "query": "nike air max 1", "ref_price": 75,
         "extra_in": 0.5, "exclude": ["kids", "infant", "toddler", "junior"], "must_have": [],
         "typo_extra": {"max": ["mx", "maxx", "amx"]},
         "strategies": ["bin", "auction", "typo", "offer", "local", "lot"]},
        {"name": "Pokemon booster box", "query": "pokemon booster box sealed", "ref_price": 110,
         "extra_in": 1.0, "exclude": ["empty", "opened", "proxy", "custom"], "must_have": [],
         "strategies": ["bin", "auction", "typo", "offer"]},
    ],
}

EXCLUDE_ALWAYS = ["replica", "fake", "counterfeit", "unauthorised", "unauthorized", "1:1", "reproduction"]
RISK_WORDS = ["spares", "repair", "for parts", "faulty", "not working", "broken", "damaged",
              "read description", "see description", "no returns", "cracked"]
BRAND_TYPOS = {
    "jordan": ["jordon", "jorden", "jordn"], "adidas": ["addidas", "adiddas", "adidass"],
    "nike": ["nikee", "nkie"], "converse": ["convers", "converce"], "balance": ["balence", "ballance"],
    "pokemon": ["pokeman", "pokemen", "pokimon"], "lego": ["legp", "lgeo"], "yeezy": ["yeezey", "yezzy"],
    "dunk": ["dunck", "dunkk"], "canon": ["cannon", "canan"], "sony": ["soney", "sonny"],
    "nintendo": ["nintedo", "nintando"], "asics": ["ascis", "asic"], "salomon": ["solomon", "salamon"],
    "mizuno": ["mizunno", "mizuna"], "topps": ["tops", "topp"], "labubu": ["lububu", "labbubu", "laboobu"],
    "reebok": ["reebock", "rebok"], "burberry": ["burbery", "burburry"], "moncler": ["monclear", "moncleer"],
}


# ---------- pure maths (same fee model as the Flip finder page) ----------
def net_for(price, fee_pct, fixed, postage):
    return price * (1 - fee_pct / 100) - fixed - postage


def walk_cost(ref, cfg):
    """Highest total cost (item + postage in + extras) that still meets min ROI and min profit."""
    net = net_for(ref, cfg["sell_fee_pct"], cfg["sell_fixed_fee"], cfg["sell_postage"])
    return max(0.0, min(net / (1 + cfg["min_roi"] / 100), net - cfg["min_profit"]))


def floor2(x):
    return math.floor(x * 100 + 1e-9) / 100


def typo_variants(word, limit=8):
    w = word.lower()
    out = [t for t in BRAND_TYPOS.get(w, []) if t != w]
    if len(w) >= 5:
        for i in range(1, len(w) - 1):
            out.append(w[:i] + w[i + 1:])
        for i in range(1, len(w) - 2):
            out.append(w[:i] + w[i + 1] + w[i] + w[i + 2:])
    seen, res = set(), []
    for t in out:
        if t != w and t not in seen and t.isalpha():
            seen.add(t)
            res.append(t)
    return res[:limit]


def pick_typo_word(query):
    words = [x for x in query.split() if x.isalpha() and len(x) >= 4]
    for x in words:
        if x.lower() in BRAND_TYPOS:
            return x
    return max(words, key=len) if words else None


def lot_count(title):
    m = re.search(r"\b(\d{1,3})\s*(?:x\s*)?(?:pairs?|items?|cards?|packs?|sets?|boxes|figures?|games?|pcs|pieces)\b", title.lower())
    return int(m.group(1)) if m else None


def apply_env(cfg):
    """Let cloud runs keep private values in secrets instead of config.json."""
    if os.environ.get("NTFY_TOPIC"):
        cfg["ntfy_topic"] = os.environ["NTFY_TOPIC"].strip()
    if os.environ.get("POSTCODE"):
        cfg["postcode"] = os.environ["POSTCODE"].strip()
    return cfg


def parse_dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


# ---------- eBay client ----------
class Ebay:
    def __init__(self, cid, secret):
        self.cid, self.secret, self.tok, self.exp, self.calls = cid, secret, None, 0, 0

    def token(self):
        if self.tok and time.time() < self.exp - 60:
            return self.tok
        auth = base64.b64encode(f"{self.cid}:{self.secret}".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials",
                                       "scope": "https://api.ebay.com/oauth/api_scope"}).encode()
        req = urllib.request.Request(API + "/identity/v1/oauth2/token", data=body, headers={
            "Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
        self.tok, self.exp = d["access_token"], time.time() + int(d.get("expires_in", 7200))
        return self.tok

    def search(self, params, tag=None, ctx=None):
        url = API + "/buy/browse/v1/item_summary/search?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        hdr = {"Authorization": "Bearer " + self.token(), "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB"}
        if ctx:
            hdr["X-EBAY-C-ENDUSERCTX"] = ctx
        for attempt in (1, 2):
            try:
                self.calls += 1
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=30) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.tok = None
                    hdr["Authorization"] = "Bearer " + self.token()
                    continue
                if e.code == 429:
                    raise RuntimeError("eBay rate limit reached. Try again later or scan less often.")
                msg = e.read().decode("utf-8", "ignore")[:300]
                if e.code == 400 and params.get("sort") == "endingSoonest":
                    return self.search(dict(params, sort="EndingSoonest"), tag, ctx)
                print(f"  ! eBay returned {e.code} for {tag}: {msg}", file=sys.stderr)
                return {}
        return {}


# ---------- search plan ----------
def plan(w, cfg):
    """Return [(strategy, params)] for one watched item."""
    ref = float(w["ref_price"])
    cap = max(0.0, walk_cost(ref, cfg) - float(w.get("extra_in", 0)))
    base = {"q": w["query"], "limit": "50"}
    cur = "priceCurrency:GBP,deliveryCountry:GB"
    out = []
    for s in w.get("strategies", ["bin", "auction"]):
        p = dict(base)
        if s == "bin":
            p.update(filter=f"buyingOptions:{{FIXED_PRICE}},price:[1..{cap:.2f}],{cur}", sort="newlyListed")
        elif s == "auction":
            p.update(filter=f"buyingOptions:{{AUCTION}},price:[0..{cap:.2f}],{cur}", sort="endingSoonest")
        elif s == "offer":
            p.update(filter=f"buyingOptions:{{BEST_OFFER}},price:[1..{cap * 1.6:.2f}],{cur}", sort="newlyListed")
        elif s == "typo":
            pairs = []
            word = w.get("typo_word") or pick_typo_word(w["query"])
            if word:
                pairs.append((word, typo_variants(word)))
            for k, v in (w.get("typo_extra") or {}).items():
                pairs.append((k, list(v)))
            for word, vs in pairs:
                if not vs or not re.search(r"\b" + re.escape(word) + r"\b", w["query"], flags=re.I):
                    continue
                q = re.sub(r"\b" + re.escape(word) + r"\b", "(" + ",".join(vs) + ")", w["query"], count=1, flags=re.I)
                pp = dict(base)
                pp.update(q=q, filter=f"buyingOptions:{{FIXED_PRICE|AUCTION|BEST_OFFER}},price:[1..{cap * 1.2:.2f}],{cur}", sort="newlyListed")
                out.append((s, pp))
            continue
        elif s == "local":
            pc = re.sub(r"\s+", "", cfg.get("postcode", ""))
            if not pc:
                continue
            p.update(filter=("buyingOptions:{FIXED_PRICE|AUCTION|BEST_OFFER},deliveryOptions:{SELLER_ARRANGED_LOCAL_PICKUP},"
                             f"pickupCountry:GB,pickupPostalCode:{pc},pickupRadius:{int(cfg.get('radius_miles', 25))},"
                             f"pickupRadiusUnit:mi,price:[1..{cap * 1.3:.2f}],priceCurrency:GBP"), sort="newlyListed")
        elif s == "lot":
            p["q"] = w["query"] + " (job lot,bundle,collection,bulk)"
            p.update(filter=f"buyingOptions:{{FIXED_PRICE|AUCTION}},price:[1..{ref * 4:.2f}],{cur}", sort="newlyListed")
        else:
            continue
        out.append((s, p))
    return out


# ---------- scoring ----------
def shipping(raw, tag, cfg):
    opts = raw.get("shippingOptions") or []
    costs = []
    for o in opts:
        c = (o.get("shippingCost") or {}).get("value")
        if c is not None:
            costs.append(float(c))
    if costs:
        return min(costs), False
    return (0.0, False) if tag == "local" else (float(cfg["assume_postage_in"]), True)


def evaluate(raw, tag, w, cfg, now):
    title = raw.get("title", "")
    tl = title.lower()
    if any(x in tl for x in EXCLUDE_ALWAYS + [e.lower() for e in w.get("exclude", [])]):
        return None
    must = [m.lower() for m in w.get("must_have", [])]
    if tag != "typo" and must and not all(m in tl for m in must):
        return None
    try:
        price = float(raw["price"]["value"])
    except Exception:
        return None
    ship, guessed = shipping(raw, tag, cfg)
    extra = float(w.get("extra_in", 0))
    ref = float(w["ref_price"])
    net = net_for(ref, cfg["sell_fee_pct"], cfg["sell_fixed_fee"], cfg["sell_postage"])
    walk_total = walk_cost(ref, cfg)
    walk_item = floor2(walk_total - ship - extra)
    cost = price + ship + extra
    profit = net - cost
    roi = profit / cost * 100 if cost > 0 else 0
    opts = raw.get("buyingOptions", [])
    sel = raw.get("seller") or {}
    try:
        fb = float(sel.get("feedbackPercentage") or 100)
    except Exception:
        fb = 100.0
    score = int(sel.get("feedbackScore") or 0)
    flags = []
    if fb < 97 or score < 10:
        flags.append(f"RISK seller {fb:.0f}%/{score}")
    if any(r in tl for r in RISK_WORDS):
        flags.append("RISK wording")
    if guessed:
        flags.append("postage guessed")
    if tag == "typo":
        flags.append("typo listing")
    if tag == "local":
        flags.append("collection")
    d = {"item_id": raw.get("itemId"), "name": w["name"], "title": title, "price": price, "ship": ship,
         "cost": cost, "ref": ref, "profit": profit, "roi": roi, "walk_item": walk_item,
         "url": raw.get("itemWebUrl", ""), "bids": raw.get("bidCount"), "ends": "", "extra": "", "flags": flags,
         "action": None, "rank": 9, "score": 0.0}
    is_auction = "AUCTION" in opts and "FIXED_PRICE" not in opts
    if tag == "lot":
        n = lot_count(title)
        if not n:
            return None
        per = (price + ship) / n
        if per > walk_total:
            return None
        d.update(action="LOT", rank=5, score=walk_total - per,
                 extra=f"~£{per:.2f} each for {n}; walk-away £{walk_total:.2f} each. Check what is actually in it")
        return d
    if is_auction:
        end = parse_dt(raw.get("itemEndDate", ""))
        if not end:
            return None
        hrs = (end - now).total_seconds() / 3600
        if hrs < 0 or hrs > cfg["ending_within_hours"]:
            return None
        head = walk_item - price
        if head <= 0:
            return None
        local_end = end.astimezone(UK)
        d["ends"] = local_end.strftime("%a %H:%M")
        if (raw.get("bidCount") or 0) == 0:
            flags.append("0 bids")
        if 0 <= local_end.hour < 6:
            flags.append("ends overnight")
        d.update(action="BID", rank=3, score=head,
                 extra=f"max bid £{walk_item:.2f}, ends {d['ends']} ({hrs:.1f}h), {raw.get('bidCount') or 0} bids")
        return d
    if "BEST_OFFER" in opts and price > walk_item:
        if walk_item < price * 0.6:
            return None
        open_offer = floor2(min(price * 0.75, walk_item * 0.85))
        d.update(action="OFFER", rank=4, score=walk_item - open_offer,
                 extra=f"open at £{open_offer:.2f}, walk away above £{walk_item:.2f}")
        return d
    if price <= walk_item:
        d.update(action="COLLECT" if tag == "local" else "BUY", rank=1 if tag != "local" else 2, score=profit)
        created = parse_dt(raw.get("itemCreationDate", ""))
        if created:
            mins = (now - created).total_seconds() / 60
            if 0 <= mins < 720:
                d["extra"] = f"listed {mins:.0f}m ago" if mins < 90 else f"listed {mins / 60:.1f}h ago"
        return d
    return None


# ---------- output ----------
def fmt(d):
    base = f"{d['action']:<7} {d['name']:<18} {d['title'][:58]:<58} £{d['price']:.2f}+£{d['ship']:.2f}"
    tail = f"profit £{d['profit']:.0f} ({d['roi']:.0f}%)"
    if d["action"] in ("BID", "OFFER", "LOT"):
        tail = d["extra"]
    elif d["extra"]:
        tail += f", {d['extra']}"
    fl = f"  [{'; '.join(d['flags'])}]" if d["flags"] else ""
    return f"{base}  {tail}{fl}\n         {d['url']}"


def write_csv(path, deals):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        if new:
            wr.writerow(["time", "action", "item", "title", "price", "postage", "total_cost", "ref_price",
                         "profit", "roi_pct", "walk_away_item_price", "ends", "bids", "flags", "url"])
        t = datetime.now(UK).isoformat(timespec="seconds")
        for d in deals:
            wr.writerow([t, d["action"], d["name"], d["title"], f"{d['price']:.2f}", f"{d['ship']:.2f}", f"{d['cost']:.2f}",
                         f"{d['ref']:.2f}", f"{d['profit']:.2f}", f"{d['roi']:.0f}", f"{d['walk_item']:.2f}",
                         d["ends"], d["bids"], "; ".join(d["flags"]), d["url"]])


def is_new(db, d):
    row = db.execute("SELECT price FROM seen WHERE item_id=?", (d["item_id"],)).fetchone()
    now = datetime.now(UK).isoformat(timespec="seconds")
    if row is None:
        db.execute("INSERT INTO seen VALUES (?,?,?)", (d["item_id"], d["price"], now))
        db.commit()
        return True
    if d["price"] <= row[0] * 0.9:
        db.execute("UPDATE seen SET price=?, first_seen=? WHERE item_id=?", (d["price"], now, d["item_id"]))
        db.commit()
        return True
    return False


def notify(cfg, d):
    topic = cfg.get("ntfy_topic", "").strip()
    if not topic:
        return
    body = f"{d['title']}\n£{d['price']:.2f} + £{d['ship']:.2f} postage. {d['extra'] or ('profit £%.0f' % d['profit'])}"
    if d["flags"]:
        body += "\n" + "; ".join(d["flags"])
    req = urllib.request.Request("https://ntfy.sh/" + urllib.parse.quote(topic), data=body.encode("utf-8"), headers={
        "Title": f"{d['action']} {d['name']}".encode("ascii", "ignore").decode(), "Click": d["url"], "Tags": "moneybag",
        "Priority": "high" if d["action"] in ("BUY", "COLLECT", "BID") else "default"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"  ! alert failed: {e}", file=sys.stderr)


def run_once(cfg, api, db, args):
    now = datetime.now(timezone.utc)
    ctx = None
    pc = re.sub(r"\s+", "", cfg.get("postcode", ""))
    if pc:
        ctx = f"contextualLocation=country%3DGB%2Czip%3D{pc}"
    best = {}
    for w in cfg["watchlist"]:
        if not w.get("ref_price"):
            print(f"  ! skipping '{w.get('name')}': set ref_price from an eBay sold search", file=sys.stderr)
            continue
        print(f"Scanning {w['name']} (walk-away total £{walk_cost(float(w['ref_price']), cfg):.2f})")
        for tag, params in plan(w, cfg):
            data = api.search(params, tag, ctx)
            for raw in data.get("itemSummaries", []) or []:
                d = evaluate(raw, tag, w, cfg, now)
                if not d:
                    continue
                old = best.get(d["item_id"])
                if old is None or d["rank"] < old["rank"]:
                    if old:
                        d["flags"] = list(dict.fromkeys(d["flags"] + old["flags"]))
                    best[d["item_id"]] = d
                else:
                    old["flags"] = list(dict.fromkeys(old["flags"] + d["flags"]))
            time.sleep(0.25 if not args.demo else 0)
    deals = sorted(best.values(), key=lambda x: (any(f.startswith("RISK") for f in x["flags"]), x["rank"], -x["score"]))
    fresh = [d for d in deals if is_new(db, d)]
    print(f"\n{len(deals)} qualifying listings, {len(fresh)} new. eBay calls this run: {api.calls}\n")
    for d in fresh:
        print(fmt(d))
    if fresh:
        write_csv(args.csv, fresh)
        print(f"\nSaved to {args.csv}")
        if not args.no_alert and not args.demo:
            for d in [x for x in fresh if x["action"] != "LOT"][:int(cfg.get("max_alerts_per_run", 5))]:
                notify(cfg, d)
    print("\nBid in the last seconds, never early. Check photos and seller history, and confirm authenticity before you pay.")
    return fresh


# ---------- demo data ----------
class DemoEbay:
    calls = 0

    def search(self, params, tag=None, ctx=None):
        self.calls += 1
        now = datetime.now(timezone.utc)
        night = datetime.now(UK).replace(hour=3, minute=20, second=0, microsecond=0)
        if night < datetime.now(UK):
            night += timedelta(days=1)

        def it(i, title, price, ship=3.49, opts=("FIXED_PRICE",), fb="99.5", sc=340, bids=None, end=None, made=20):
            d = {"itemId": f"demo{i}", "title": title, "price": {"value": str(price), "currency": "GBP"},
                 "itemWebUrl": f"https://www.ebay.co.uk/itm/demo{i}", "buyingOptions": list(opts),
                 "seller": {"feedbackPercentage": fb, "feedbackScore": sc},
                 "itemCreationDate": (now - timedelta(minutes=made)).isoformat()}
            if ship is not None:
                d["shippingOptions"] = [{"shippingCost": {"value": str(ship)}}]
            if bids is not None:
                d["bidCount"] = bids
            if end:
                d["itemEndDate"] = end.astimezone(timezone.utc).isoformat()
            return d

        if tag == "bin":
            return {"itemSummaries": [
                it(1, "Nike Air Max 1 OG Red UK 9 worn once", 32.00),
                it(2, "Nike Air Max 1 black UK 8", 68.00, 3.0),
                it(3, "Nike Air Max 1 replica style UK 9", 20.00),
                it(4, "Nike Air Max 1 UK 7 BNIB", 30.00, fb="85.0", sc=4)]}
        if tag == "auction":
            return {"itemSummaries": [
                it(5, "Nike Air Max 1 white UK 10", 21.00, opts=("AUCTION",), bids=0, end=night),
                it(6, "Nike Air Max 1 grey UK 9", 55.00, opts=("AUCTION",), bids=5, end=now + timedelta(hours=2))]}
        if tag == "typo":
            return {"itemSummaries": [it(7, "Nike Air Mx 1 trainers size 9 mens", 24.00)]}
        if tag == "offer":
            return {"itemSummaries": [it(8, "Nike Air Max 1 Anniversary UK 10 ono", 60.00, 4.0, opts=("FIXED_PRICE", "BEST_OFFER"))]}
        if tag == "local":
            return {"itemSummaries": [it(9, "Nike Air Max 1 collection only", 30.00, ship=None, opts=("FIXED_PRICE",), fb="98.0", sc=60)]}
        if tag == "lot":
            return {"itemSummaries": [it(10, "Job lot 6 pairs Nike Air Max trainers mixed sizes", 90.00, 8.0)]}
        return {"itemSummaries": []}


def main():
    ap = argparse.ArgumentParser(description="Find underpriced eBay UK listings and compute walk-away prices.")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--csv", default=os.path.join(HERE, "deals.csv"))
    ap.add_argument("--init", action="store_true", help="write an example config.json")
    ap.add_argument("--force", action="store_true", help="with --init, overwrite an existing config")
    ap.add_argument("--demo", action="store_true", help="run on built-in sample listings, no eBay keys needed")
    ap.add_argument("--once", action="store_true", help="one live scan")
    ap.add_argument("--loop", type=int, metavar="MINUTES", help="scan repeatedly")
    ap.add_argument("--no-alert", action="store_true", help="do not send phone alerts")
    args = ap.parse_args()

    if args.init:
        if os.path.exists(args.config) and not args.force:
            sys.exit(f"{args.config} exists. Use --force to overwrite.")
        with open(args.config, "w", encoding="utf-8") as f:
            json.dump(EXAMPLE_CONFIG, f, indent=2)
        sys.exit(f"Wrote {args.config}. Set ref_price for each item from an eBay sold search.")

    cfg = json.loads(json.dumps(EXAMPLE_CONFIG))
    if os.path.exists(args.config):
        cfg.update(json.load(open(args.config, encoding="utf-8")))
    apply_env(cfg)
    if args.demo:
        cfg["ending_within_hours"] = 30
        cfg["postcode"] = cfg.get("postcode") or "S1 1AA"
        cfg["watchlist"] = [EXAMPLE_CONFIG["watchlist"][0]]
        db = sqlite3.connect(":memory:")
        api = DemoEbay()
    else:
        cid, sec = os.environ.get("EBAY_CLIENT_ID"), os.environ.get("EBAY_CLIENT_SECRET")
        if not (cid and sec):
            sys.exit("Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET, or try --demo first.")
        db = sqlite3.connect(os.environ.get("FLIP_DB") or os.path.join(HERE, "seen.db"))
        api = Ebay(cid, sec)
    db.execute("CREATE TABLE IF NOT EXISTS seen (item_id TEXT PRIMARY KEY, price REAL, first_seen TEXT)")

    if not (args.demo or args.once or args.loop):
        ap.print_help()
        return
    try:
        while True:
            run_once(cfg, api, db, args)
            if not args.loop:
                break
            print(f"\nNext scan in {args.loop} minutes. Ctrl+C to stop.\n")
            time.sleep(args.loop * 60)
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
