#!/usr/bin/env python3
"""
domo_app_formulas.py -- READ-ONLY: list the beast modes (formulas) used on every
card of a Domo App Studio app.

Flow
----
  1. App          -> pages and subpages
  2. Each page    -> cards
  3. Each card    -> GET /api/content/v2/cards  -> its "functions" (beast mode ids + names)
  4. Each function-> POST /api/query/v1/functions/search  -> match by id -> expression
                     (fallback: GET /api/query/v1/functions/template/<id>)
  5. Output       -> CSVs: one row per beast mode per card, plus a unique glossary

Safety
------
* get() sends GET. search_functions() sends one POST that is hard-locked to
  /api/query/v1/functions/search (a read: it lists beast modes). There is no code
  path for PUT / PATCH / DELETE or any other POST, so nothing in Domo can change.
* The cookie is read from DOMO_COOKIE or a hidden prompt. It is never printed or saved.
* The only files written are local outputs in --out.

Usage
-----
  python domo_app_formulas.py            # prompts: domain, cookie (hidden), app id
  python domo_app_formulas.py --probe <cardId>      # inspect one card + the search
  python domo_app_formulas.py --dump-raw            # keep raw JSON responses locally
Domo's content endpoints are internal and undocumented; response shapes can differ.
"""

import argparse
import csv
import getpass
import json
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests

# ---- endpoints (all read-only) -------------------------------------------------
APP_ENDPOINTS = [
    ("/api/content/v1/dataapps/{id}", {"includeHiddenViews": "true", "authoring": "true"}),
    ("/api/content/v1/dataapps/{id}", {}),
    ("/api/content/v1/dataapps/{id}/views", {}),
]
PAGE_CARD_ENDPOINTS = [
    ("/api/content/v3/stacks/{id}/cards", {}),
    ("/api/content/v4/pages/layouts/{id}", {}),
]
CARD_V2 = ("/api/content/v2/cards", {"urns": "{id}", "includeFiltered": "true",
                                      "parts": "metadata,properties,datasources,subscriptions,drillPath"})
CARD_V2_ALT = [("/api/content/v2/cards", {"urn": "{id}"}), ("/api/content/v2/cards/{id}", {})]
FUNCTIONS_SEARCH = "/api/query/v1/functions/search"          # POST (read-only search)
TEMPLATE_ENDPOINT = "/api/query/v1/functions/template/{id}"   # GET one beast mode

EXPR_KEYS = ("expression", "formula", "calculation", "calc")
NAME_KEYS = ("name", "title", "alias", "label")


# ---- read-only HTTP client -----------------------------------------------------
class ReadOnlyClient:
    def __init__(self, instance, cookie, delay=0.25, dump_dir=None):
        host = instance if "." in instance else f"{instance}.domo.com"
        self.base = f"https://{host}"
        self.delay = delay
        self.dump_dir = Path(dump_dir) if dump_dir else None
        if self.dump_dir:
            self.dump_dir.mkdir(parents=True, exist_ok=True)
        self.s = requests.Session()
        cookie = cookie.strip()
        if cookie.lower().startswith("cookie:"):
            cookie = cookie[7:].strip()
        self.s.headers.update({"Cookie": cookie, "Accept": "application/json",
                               "User-Agent": "Mozilla/5.0 (read-only docs script)"})
        sid = os.environ.get("DOMO_SID")
        if sid:
            self.s.headers["X-DOMO-Authentication"] = sid.strip()

    def _send(self, fn, path, label, **kw):
        for attempt in range(4):
            try:
                r = fn(self.base + path, timeout=60, **kw)
            except requests.RequestException as e:
                print(f"  ! network error on {path}: {e}", file=sys.stderr)
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            time.sleep(self.delay)
            try:
                data = r.json() if r.content else None
            except ValueError:
                data = None
            self._dump(path, label, r.status_code, data)
            return r.status_code, data
        return 0, None

    def get(self, path, params=None):
        return self._send(self.s.get, path, params, params=params)

    def search_functions(self, body):
        """The ONLY POST in this script, locked to the beast mode search (a read)."""
        return self._send(self.s.post, FUNCTIONS_SEARCH, body, json=body)

    def _dump(self, path, label, status, data):
        if not self.dump_dir or data is None:
            return
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", path + ("_" + json.dumps(label) if label else ""))[:150]
        (self.dump_dir / f"{status}_{name}.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def fill(params, ident):
    return {k: (v.replace("{id}", str(ident)) if isinstance(v, str) else v)
            for k, v in (params or {}).items()}


# ---- JSON helpers --------------------------------------------------------------
def walk(obj):
    stack = [obj]
    while stack:
        cur = stack.pop()
        yield cur
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def is_id(v):
    return isinstance(v, (int, str)) and str(v).isdigit() and len(str(v)) >= 4


def pick(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (str, int)) and str(v).strip() != "":
            return v
    return None


# ---- steps 1-2: app -> pages -> cards -----------------------------------------
def collect_page_ids(app_json):
    out, seen = [], set()

    def add(v):
        if is_id(v) and str(v) not in seen:
            seen.add(str(v))
            out.append(str(v))

    for node in walk(app_json):
        if isinstance(node, dict):
            for k in ("viewId", "pageId"):
                if k in node:
                    add(node[k])
            for k in ("views", "pages", "children", "subPages", "subpages"):
                v = node.get(k)
                if isinstance(v, list):
                    for item in v:
                        add(item.get("viewId") or item.get("pageId") or item.get("id")
                            if isinstance(item, dict) else item)
    return out


def collect_card_ids(obj):
    ids, seen = [], set()

    def add(v):
        if is_id(v) and str(v) not in seen:
            seen.add(str(v))
            ids.append(str(v))

    cards = obj.get("cards") if isinstance(obj, dict) else obj
    if isinstance(cards, list):
        for c in cards:
            if isinstance(c, dict):
                add(c.get("id") or c.get("cardId"))
    for node in walk(obj):
        if isinstance(node, dict):
            for k in ("cardId", "cardUrn"):
                if k in node:
                    add(node[k])
    return ids


def discover_pages(cli, app_id):
    pages = []
    for path, params in APP_ENDPOINTS:
        st, data = cli.get(path.format(id=app_id), fill(params, app_id))
        if st == 200 and data:
            for p in collect_page_ids(data):
                if p not in pages:
                    pages.append(p)
            if pages:
                break
    return pages


def discover_cards(cli, page_id):
    ids = []
    for path, params in PAGE_CARD_ENDPOINTS:
        st, data = cli.get(path.format(id=page_id), fill(params, page_id))
        if st == 200 and data:
            for c in collect_card_ids(data):
                if c not in ids:
                    ids.append(c)
    return ids


# ---- step 3: card (v2) -> functions -------------------------------------------
def fetch_card_v2(cli, card_id):
    """First v2 response that contains a 'functions' entry; else the first 200 response."""
    first = None
    for path, params in [CARD_V2] + CARD_V2_ALT:
        st, data = cli.get(path.format(id=card_id), fill(params, card_id))
        if st == 200 and data:
            first = first or data
            if card_functions(data):
                return data
    return first


def guess_title(obj, card_id):
    for node in walk(obj):
        if isinstance(node, dict) and str(node.get("id") or node.get("cardId") or "") == str(card_id):
            for k in ("title", "cardTitle", "name"):
                if isinstance(node.get(k), str) and node[k].strip():
                    return node[k].strip()
    return ""


def card_functions(card_json):
    """Every entry under a 'functions' key -> list of {'id','name','raw'} (deduped by id/name)."""
    out, seen = [], set()
    for node in walk(card_json):
        if not (isinstance(node, dict) and "functions" in node):
            continue
        v = node["functions"]
        if isinstance(v, dict):
            items = [dict(val, id=val.get("id", k)) if isinstance(val, dict) else k
                     for k, val in v.items()]
        elif isinstance(v, list):
            items = v
        else:
            continue
        for it in items:
            if isinstance(it, dict):
                fid = pick(it, ("id", "functionId", "beastModeId", "templateId", "legacyId"))
                name = pick(it, NAME_KEYS)
            elif isinstance(it, (str, int)):
                fid, name = it, None
            else:
                continue
            key = (str(fid), str(name))
            if fid is None and name is None or key in seen:
                continue
            seen.add(key)
            out.append({"id": str(fid) if fid is not None else "",
                        "name": str(name) if name is not None else "",
                        "raw": it if isinstance(it, dict) else {}})
    return out


# ---- step 4: search by id -> expression ----------------------------------------
def _items(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("results", "templates", "functions", "items", "data", "beastModes"):
            if isinstance(data.get(k), list):
                return data[k]
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def _matches(item, fid):
    if not isinstance(item, dict) or not fid:
        return False
    return any(str(v).strip().lower() == fid.lower()
               for k, v in item.items()
               if k in ("id", "legacyId", "legacy_id", "templateId") and v is not None)


def resolve_function(cli, fn, search_cache, tpl_cache):
    """Find the beast mode record for fn['id'] using the search, then read its expression."""
    fid, name = fn["id"], fn["name"]
    rec = None
    if fn["raw"] and pick(fn["raw"], EXPR_KEYS):
        rec = fn["raw"]
    # (a) search by name, match on id  (b) search by id filter, match on id
    attempts = []
    if name:
        attempts.append(("name:" + name, {"name": name, "filters": [], "limit": 100, "offset": 0}))
    if fid:
        for field in ("id", "ids", "legacyId"):
            attempts.append((f"{field}:{fid}", {"name": "", "limit": 100, "offset": 0,
                                                 "filters": [{"field": field, "value": [fid]}]}))
    for key, body in ([] if rec else attempts):
        if key not in search_cache:
            st, data = cli.search_functions(body)
            search_cache[key] = _items(data) if st == 200 else []
        for item in search_cache[key]:
            if _matches(item, fid):
                rec = item
                break
        if rec:
            break
    via = "functions/search (matched by id)"
    # confirm / complete via template when we have a numeric id, or the record lacks an expression
    num = (rec or {}).get("id", fid)
    if (not rec or not pick(rec, EXPR_KEYS)) and str(num).isdigit():
        if str(num) not in tpl_cache:
            st, tpl = cli.get(TEMPLATE_ENDPOINT.format(id=num))
            tpl_cache[str(num)] = tpl if st == 200 and isinstance(tpl, dict) else None
        tpl = tpl_cache[str(num)]
        if tpl:
            rec = {**(rec or {}), **tpl}
            via = "functions/template/<id> (fallback)"
    if not rec or not pick(rec, EXPR_KEYS):
        return {"id": fid, "name": name, "expression": "UNRESOLVED", "used_via": "id/name found on card, not found in search"}
    return {"id": str(rec.get("id", fid)), "name": str(pick(rec, NAME_KEYS) or name),
            "expression": pick(rec, EXPR_KEYS), "used_via": via}


# ---- probe ----------------------------------------------------------------------
def probe(cli, card_id):
    print(f"Probing card {card_id} (read-only)\n")
    for path, params in [CARD_V2] + CARD_V2_ALT:
        st, data = cli.get(path.format(id=card_id), fill(params, card_id))
        keys = list(data.keys())[:12] if isinstance(data, dict) else (
            f"list[{len(data)}]" if isinstance(data, list) else None)
        fns = card_functions(data) if data else []
        print(f"  {st}  {path.format(id=card_id)}  top-level: {keys}  functions found: {len(fns)}")
        for f in fns[:3]:
            print(f"       id={f['id']!r} name={f['name']!r} raw keys={list(f['raw'].keys())[:8]}")
        if fns:
            rec = resolve_function(cli, fns[0], {}, {})
            print(f"       first function resolves to: {rec['name']!r} | {str(rec['expression'])[:80]} | {rec['used_via']}")
            return


# ---- main -----------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Read-only: list USED beast modes on all cards of a Domo app.")
    ap.add_argument("--instance", help="e.g. mycompany (or mycompany.domo.com). Prompted if omitted")
    ap.add_argument("--app-id", help="App Studio app id (number in the app URL). Prompted if omitted")
    ap.add_argument("--page-ids", help="Comma-separated page ids; skips app discovery")
    ap.add_argument("--probe", metavar="CARD_ID", help="Inspect one card and exit")
    ap.add_argument("--out", default="domo_formulas_out", help="Output folder (local)")
    ap.add_argument("--dump-raw", action="store_true", help="Save raw JSON responses locally")
    ap.add_argument("--delay", type=float, default=0.25, help="Seconds between calls")
    args = ap.parse_args()

    instance = (args.instance or os.environ.get("DOMO_INSTANCE") or "").strip()
    if not instance:
        instance = input("Domo domain (e.g. mycompany  or  mycompany.domo.com): ").strip()
    instance = re.sub(r"^https?://", "", instance).split("/")[0]
    if not instance:
        sys.exit("No domain provided.")
    cookie = os.environ.get("DOMO_COOKIE") or getpass.getpass("Paste Domo Cookie header (hidden): ")
    if not cookie.strip():
        sys.exit("No cookie provided.")
    if not args.probe and not args.page_ids:
        app_id = (args.app_id or "").strip() or input("App ID to document (number in the app URL): ").strip()
        m = re.search(r"(\d{4,})", app_id)
        if not m:
            sys.exit("No valid app ID provided.")
        args.app_id = m.group(1)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cli = ReadOnlyClient(instance, cookie, args.delay, (out_dir / "raw") if args.dump_raw else None)

    if args.probe:
        probe(cli, args.probe)
        return

    # 1) pages and subpages
    pages = [p.strip() for p in args.page_ids.split(",")] if args.page_ids else discover_pages(cli, args.app_id)
    if not pages:
        sys.exit("No pages found. Cookie expired? Check the app id, or pass --page-ids. Use --dump-raw to inspect.")
    print(f"Pages/subpages found: {len(pages)}")

    # 2) cards per page
    card_pages = defaultdict(list)
    for p in pages:
        for c in discover_cards(cli, p):
            card_pages[c].append(p)
    print(f"Unique cards found: {len(card_pages)}")

    # 3 + 4) per card: v2 -> functions -> search by id
    rows, search_cache, tpl_cache, resolved = [], {}, {}, {}
    for n, (cid, plist) in enumerate(card_pages.items(), 1):
        data = fetch_card_v2(cli, cid)
        if not data:
            print(f"  [{n}/{len(card_pages)}] card {cid}: could not fetch (v2)", file=sys.stderr)
            continue
        title = guess_title(data, cid)
        fns = card_functions(data)
        for fn in fns:
            key = fn["id"] or fn["name"]
            if key not in resolved:
                resolved[key] = resolve_function(cli, fn, search_cache, tpl_cache)
            r = resolved[key]
            rows.append(dict(card_id=cid, card_title=title, page_ids="|".join(plist),
                             formula_name=r["name"] or fn["name"], formula_id=r["id"] or fn["id"],
                             expression=r["expression"], used_via=r["used_via"]))
        print(f"  [{n}/{len(card_pages)}] {cid} '{title}': {len(fns)} beast modes")
        if not fns:
            print(f"      no 'functions' found on card {cid} (use --probe {cid} / --dump-raw)", file=sys.stderr)

    # 5) outputs (local files)
    fields = ["card_id", "card_title", "page_ids", "formula_name", "formula_id", "expression", "used_via"]
    with open(out_dir / "formulas_by_card.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    (out_dir / "formulas_by_card.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    uniq = {}
    for r in rows:
        key = (r["formula_name"].strip().lower(), re.sub(r"\s+", " ", str(r["expression"])).strip())
        u = uniq.setdefault(key, dict(name=r["formula_name"], expr=r["expression"], cards=[]))
        u["cards"].append(f'{r["card_id"]}:{r["card_title"]}')
    by_name = defaultdict(set)
    for (name, expr) in uniq:
        by_name[name].add(expr)
    with open(out_dir / "glossary_unique.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["formula_name", "expression", "used_on_card_count", "same_name_different_formula", "cards"])
        for (name, _), u in sorted(uniq.items()):
            w.writerow([u["name"], u["expr"], len(u["cards"]),
                        "YES" if len(by_name[name]) > 1 else "", " | ".join(u["cards"])])

    unresolved = sum(1 for r in rows if r["expression"] == "UNRESOLVED")
    print(f"\nDone. {len(rows)} rows, {len(uniq)} unique beast modes, {unresolved} unresolved.\n"
          f"  {out_dir / 'formulas_by_card.csv'}\n  {out_dir / 'glossary_unique.csv'}")


if __name__ == "__main__":
    main()
