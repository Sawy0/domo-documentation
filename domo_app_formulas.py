#!/usr/bin/env python3
"""
domo_app_formulas.py  --  READ-ONLY extraction of the beast modes (formulas)
that are actually USED on the cards of a Domo App Studio app.

Safety
------
* The HTTP client exposes only get() and search_functions(). The latter sends
  one POST, hard-locked to /api/query/v1/functions/search, which is a READ
  (it lists beast modes, like the Beast Mode Manager page does). There is no
  code path for PUT / PATCH / DELETE or any other POST, so nothing in Domo
  can be changed.
* The cookie is read from the DOMO_COOKIE env var or a hidden prompt. It is
  never printed, logged or written to disk.
* The only files written are local CSV/JSON outputs in --out.

Flow
----
 app  ->  pages / subpages  ->  cards on each page  ->  card definition
      ->  formulas defined on the card  ->  keep only those the card uses
      ->  (optional) resolve referenced beast modes via GET functions/template/<id>

NOTE: Domo's content endpoints are internal and not fully documented, and
response shapes differ between instances. The parsing is therefore generic
(it searches the JSON recursively). If something comes back empty, run with
--probe <cardId> and/or --dump-raw and adjust the CANDIDATE lists below.

Usage
-----
  python domo_app_formulas.py        # prompts for domain, cookie (hidden) and app ID
  # or non-interactive: DOMO_COOKIE='...' python domo_app_formulas.py --instance mycompany --app-id 123456789
  python domo_app_formulas.py --instance mycompany --probe 987654321
  python domo_app_formulas.py --instance mycompany --app-id 123 --page-ids 111,222   # skip app discovery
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

# --------------------------------------------------------------------------
# Candidate endpoints (all GET). Edit here if your instance differs.
# {id} is replaced with the app / page / card id.
# --------------------------------------------------------------------------
APP_ENDPOINTS = [
    ("/api/content/v1/dataapps/{id}", {"includeHiddenViews": "true", "authoring": "true"}),
    ("/api/content/v1/dataapps/{id}", {}),
    ("/api/content/v1/dataapps/{id}/views", {}),
]

PAGE_CARD_ENDPOINTS = [
    ("/api/content/v3/stacks/{id}/cards", {}),
    ("/api/content/v4/pages/layouts/{id}", {}),
]

CARD_ENDPOINTS = [
    ("/api/content/v2/cards",
     {"urns": "{id}", "parts": "metadata,properties,datasources,subscriptions,drillPath",
      "includeFiltered": "true"}),
    ("/api/content/v2/cards",
     {"urn": "{id}", "parts": "metadata,properties,datasources,subscriptions,drillPath"}),
    ("/api/content/v2/cards/{id}", {}),
    ("/api/content/v1/cards",
     {"urns": "{id}", "parts": "metadata,properties,datasources,subscriptions,drillPath",
      "includeFiltered": "true"}),
    ("/api/content/v1/cards",
     {"urn": "{id}", "parts": "metadata,properties,datasources,subscriptions,drillPath"}),
    ("/api/content/v1/cards/{id}", {}),
]

TEMPLATE_ENDPOINT = "/api/query/v1/functions/template/{id}"   # documented: GET one beast mode

EXPR_KEYS = ("formula", "expression", "calculation", "calc")
NAME_KEYS = ("name", "title", "alias", "label")
ID_KEYS = ("id", "formulaId", "calculationId", "calculation_id")


# --------------------------------------------------------------------------
# Read-only HTTP client
# --------------------------------------------------------------------------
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
        self.s.headers.update({
            "Cookie": cookie,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (read-only docs script)",
        })
        # Some Domo calls want the session id as a header; take it from the
        # cookie if the user supplied it via env var.
        sid = os.environ.get("DOMO_SID")
        if sid:
            self.s.headers["X-DOMO-Authentication"] = sid.strip()

    def get(self, path, params=None):
        """Returns (status_code, parsed_json_or_None). GET only."""
        url = self.base + path
        for attempt in range(4):
            try:
                r = self.s.get(url, params=params, timeout=60)
            except requests.RequestException as e:
                print(f"  ! network error on {path}: {e}", file=sys.stderr)
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            time.sleep(self.delay)
            if r.status_code in (401, 403) and "/api/" in path:
                # Could be an expired cookie or just no permission on this object.
                pass
            data = None
            if r.content:
                try:
                    data = r.json()
                except ValueError:
                    data = None
            self._dump(path, params, r.status_code, data)
            return r.status_code, data
        return 0, None

    def search_functions(self, body):
        """The ONLY POST in this script: read-only beast mode search."""
        path = "/api/query/v1/functions/search"
        for attempt in range(4):
            try:
                r = self.s.post(self.base + path, json=body, timeout=60)
            except requests.RequestException as e:
                print(f"  ! network error on {path}: {e}", file=sys.stderr)
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            time.sleep(self.delay)
            data = None
            try:
                data = r.json() if r.content else None
            except ValueError:
                pass
            self._dump(path, body, r.status_code, data)
            return r.status_code, data
        return 0, None

    def _dump(self, path, params, status, data):
        if not self.dump_dir or data is None:
            return
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", path + ("_" + json.dumps(params) if params else ""))[:150]
        (self.dump_dir / f"{status}_{name}.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def fill(params, ident):
    return {k: (v.replace("{id}", str(ident)) if isinstance(v, str) else v)
            for k, v in (params or {}).items()}


# --------------------------------------------------------------------------
# Generic JSON helpers
# --------------------------------------------------------------------------
def walk(obj):
    """Yield every dict / list node in a JSON tree."""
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


def collect_page_ids(app_json):
    """Find page / view ids (including nested subpages) in an app response."""
    out = []
    seen = set()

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
                        if isinstance(item, dict):
                            add(item.get("viewId") or item.get("pageId") or item.get("id"))
                        else:
                            add(item)
    return out


def collect_card_ids(obj):
    ids = []
    seen = set()

    def add(v):
        if is_id(v) and str(v) not in seen:
            seen.add(str(v))
            ids.append(str(v))

    # response shaped like {"cards": [...]} or [...]
    cards = obj.get("cards") if isinstance(obj, dict) else obj
    if isinstance(cards, list):
        for c in cards:
            if isinstance(c, dict):
                add(c.get("id") or c.get("cardId"))
    # layout-style responses: any "cardId" key anywhere
    for node in walk(obj):
        if isinstance(node, dict):
            for k in ("cardId", "cardUrn"):
                if k in node:
                    add(node[k])
    return ids


def guess_title(obj, card_id):
    for node in walk(obj):
        if isinstance(node, dict) and str(node.get("id") or node.get("cardId") or "") == str(card_id):
            for k in ("title", "cardTitle", "name"):
                if isinstance(node.get(k), str) and node[k].strip():
                    return node[k].strip()
    for node in walk(obj):
        if isinstance(node, dict) and isinstance(node.get("title"), str):
            return node["title"].strip()
    return ""


def pick(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (str, int)) and str(v).strip() != "":
            return v
    return None


def find_formulas(obj):
    """
    Recursively find formula definitions: any key containing 'formula' (e.g.
    'formulas', 'dsFormulas') that holds a list/dict of items having an
    expression-like field. Returns list of dicts.
    """
    found = {}

    def handle_items(items, scope):
        if isinstance(items, dict):
            # either {"formulas": [...]} or {id: {...}, id2: {...}}
            if any(isinstance(v, (list, dict)) for v in items.values()):
                for k, v in items.items():
                    if isinstance(v, dict) and pick(v, EXPR_KEYS):
                        v = dict(v)
                        v.setdefault("id", k)
                        handle_items([v], scope)
                    elif isinstance(v, (list, dict)) and "formula" in str(k).lower():
                        handle_items(v, f"{scope}.{k}")
            return
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    expr = pick(it, EXPR_KEYS)
                    if isinstance(expr, str) and expr.strip():
                        fid = pick(it, ID_KEYS)
                        name = pick(it, NAME_KEYS)
                        key = (str(fid), str(name), expr)
                        found.setdefault(key, {
                            "id": str(fid) if fid is not None else "",
                            "name": str(name) if name is not None else "",
                            "expression": expr,
                            "scope": scope,
                        })

    stack = [("$", obj)]
    while stack:
        path, cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                p = f"{path}.{k}"
                if "formula" in str(k).lower() and isinstance(v, (list, dict)):
                    handle_items(v, k)
                stack.append((p, v))
        elif isinstance(cur, list):
            for i, v in enumerate(cur):
                stack.append((f"{path}[{i}]", v))
    return list(found.values())


def strip_formula_blocks(obj):
    """Copy of obj without the formula-definition blocks, so we can see what
    the REST of the card references."""
    if isinstance(obj, dict):
        return {k: strip_formula_blocks(v) for k, v in obj.items()
                if not ("formula" in str(k).lower() and isinstance(v, (list, dict)))}
    if isinstance(obj, list):
        return [strip_formula_blocks(v) for v in obj]
    return obj


def referenced_numeric_ids(stripped):
    """Numeric beast-mode ids referenced by the card but not defined on it."""
    text = json.dumps(stripped)
    return set(re.findall(
        r'"(?:formulaId|calculationId|calculation_id|beastModeId)"\s*:\s*"?(\d+)', text))


def used_formulas(card_json, formulas):
    """
    A formula is 'used' if its id or name is referenced outside the formula
    definitions (columns, filters, sorts, series...), or if a used formula's
    expression references it. Returns (used_list_with_reason, unused_list).
    """
    stripped = json.dumps(strip_formula_blocks(card_json))
    reason = {}
    for i, f in enumerate(formulas):
        for label, token in (("id", f["id"]), ("name", f["name"])):
            if token and json.dumps(token) in stripped:   # exact JSON-string match
                reason[i] = f"referenced by {label}"
                break
    # transitive: used formula expressions that reference other formulas
    changed = True
    while changed:
        changed = False
        for i in list(reason):
            expr = formulas[i]["expression"]
            for j, g in enumerate(formulas):
                if j in reason or not g["name"]:
                    continue
                if f"`{g['name']}`" in expr or f"[{g['name']}]" in expr:
                    reason[j] = f"dependency of '{formulas[i]['name']}'"
                    changed = True
    used = [dict(formulas[i], used_via=reason[i]) for i in sorted(reason)]
    unused = [formulas[i] for i in range(len(formulas)) if i not in reason]
    return used, unused


# --------------------------------------------------------------------------
# Domo walk
# --------------------------------------------------------------------------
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


def fetch_card(cli, card_id):
    """Try candidate endpoints; return first JSON that contains formulas,
    else the first 200 JSON, else None."""
    first_ok = None
    for path, params in CARD_ENDPOINTS:
        st, data = cli.get(path.format(id=card_id), fill(params, card_id))
        if st == 200 and data:
            first_ok = first_ok or data
            if find_formulas(data):
                return data
    return first_ok


def resolve_templates(cli, ids, cache):
    out = []
    for bid in ids:
        if bid not in cache:
            st, data = cli.get(TEMPLATE_ENDPOINT.format(id=bid))
            cache[bid] = data if st == 200 else None
        data = cache[bid]
        if isinstance(data, dict):
            expr = pick(data, EXPR_KEYS)
            if expr:
                out.append({"id": str(bid), "name": str(pick(data, NAME_KEYS) or ""),
                            "expression": expr, "scope": "functions/template",
                            "used_via": "referenced by id (resolved from template API)"})
    return out


def probe(cli, card_id):
    print(f"Probing card {card_id} (GET only)\n")
    for path, params in CARD_ENDPOINTS:
        st, data = cli.get(path.format(id=card_id), fill(params, card_id))
        keys = list(data.keys())[:12] if isinstance(data, dict) else (
            f"list[{len(data)}]" if isinstance(data, list) else None)
        n = len(find_formulas(data)) if data else 0
        calc = sorted(find_calc_ids(data)) if data else []
        ds = sorted(find_dataset_ids(data)) if data else []
        print(f"  {st}  {path.format(id=card_id)}  top-level: {keys}  formulas found: {n}")
        print(f"       calculation ids on card: {len(calc)} {calc[:5]}   dataset ids: {ds[:3]}")
        if data:
            refs = find_function_refs(data)
            print(f"       'functions' entries on card: {len(refs)} {json.dumps(refs[:2], default=str)[:300]}")
            print(f"       names next to them: {dict(list(find_calc_names(data).items())[:5])}")
    probe_functions(cli)



# --------------------------------------------------------------------------
# Beast Mode Manager route: every beast mode + the cards/datasets it is linked to
# --------------------------------------------------------------------------
def _items_from_search(data):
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


def fetch_all_functions(cli, page_size=200, max_pages=200):
    """Pages through POST functions/search (read-only). Returns list of dicts."""
    bodies = [
        lambda off: {"name": "", "filters": [{"field": "notStatus", "value": ["HIDDEN"]}],
                     "sort": {"field": "name", "ascending": True}, "limit": page_size, "offset": off},
        lambda off: {"name": "", "filters": [], "limit": page_size, "offset": off},
    ]
    for make in bodies:
        allitems, seen, off = [], set(), 0
        ok = False
        for _ in range(max_pages):
            st, data = cli.search_functions(make(off))
            if st != 200 or data is None:
                break
            ok = True
            items = _items_from_search(data)
            new = [i for i in items if isinstance(i, dict) and str(i.get("id")) not in seen]
            if not new:
                break
            for i in new:
                seen.add(str(i.get("id")))
            allitems.extend(new)
            if len(items) < page_size:
                break
            off += page_size
        if ok and allitems:
            return allitems
    return []


def card_ids_linked(fn):
    """Card ids a beast mode is linked to (from its 'links' list)."""
    ids = set()
    for node in walk(fn.get("links", fn)):
        if isinstance(node, dict):
            res = node.get("resource", node)
            t = str(res.get("type", "")).upper() if isinstance(res, dict) else ""
            if t == "CARD" and isinstance(res, dict) and res.get("id") is not None:
                ids.add(str(res["id"]))
    return ids


def functions_by_card(functions, wanted_card_ids):
    out = defaultdict(list)
    for fn in functions:
        expr = pick(fn, EXPR_KEYS)
        if not expr:
            continue
        for cid in card_ids_linked(fn) & wanted_card_ids:
            out[cid].append({
                "id": str(fn.get("id", "")), "name": str(pick(fn, NAME_KEYS) or ""),
                "expression": expr,
                "scope": "dataset-level" if any(
                    str((l.get("resource", l) if isinstance(l, dict) else {}).get("type", "")).upper()
                    in ("DATA_SOURCE", "DATASET") for l in fn.get("links", []) if isinstance(l, dict))
                else "card-level",
                "used_via": "Beast Mode Manager link to card"})
    return out


def probe_functions(cli):
    print("\nProbing POST functions/search (read-only)...")
    fns = fetch_all_functions(cli, page_size=5, max_pages=1)
    print(f"  items returned: {len(fns)}")
    if fns:
        f = fns[0]
        print(f"  first item keys: {list(f.keys())}")
        print(f"  first item links (truncated): {json.dumps(f.get('links'))[:400]}")



# --------------------------------------------------------------------------
# Calculation-id route: card JSON holds ids like "calculation_<uuid>";
# resolve each id to its formula via beast mode records.
# --------------------------------------------------------------------------
CALC_RE = re.compile(r"calculation_[0-9A-Za-z-]{8,}")
CALC_KEYS = ("calculation_id", "calculationId", "formulaId", "beastModeId")
DATASET_KEYS = ("dataSourceId", "dataSetId", "datasetId", "datasourceId")


def find_calc_ids(card_json):
    """All calculation ids referenced anywhere in the card JSON."""
    ids = set(CALC_RE.findall(json.dumps(card_json)))
    for node in walk(card_json):
        if isinstance(node, dict):
            for k in CALC_KEYS:
                v = node.get(k)
                if isinstance(v, (str, int)) and str(v).strip():
                    ids.add(str(v))
    return ids


def find_dataset_ids(card_json):
    ids = set()
    for node in walk(card_json):
        if isinstance(node, dict):
            for k in DATASET_KEYS:
                v = node.get(k)
                if isinstance(v, str) and v:
                    ids.add(v)
    return ids


def index_functions(fns):
    """Map every short scalar value (id, legacyId, ...) of each beast mode record to it."""
    idx = {}
    for fn in fns:
        for node in walk(fn):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in EXPR_KEYS:
                        continue
                    if isinstance(v, (str, int)) and 4 <= len(str(v)) <= 80:
                        idx.setdefault(str(v), fn)
    return idx


def fetch_functions_for_dataset(cli, ds_id, cache):
    """Try a few filter spellings; keep whichever returns records (read-only POST search)."""
    if ds_id in cache:
        return cache[ds_id]
    found = []
    for field in ("dataset", "datasetId", "dataSourceId", "dataSource"):
        body = {"name": "", "filters": [{"field": field, "value": [ds_id]}],
                "limit": 200, "offset": 0}
        st, data = cli.search_functions(body)
        items = _items_from_search(data) if st == 200 else []
        # only trust it if the dataset id actually appears in the records
        if items and any(ds_id in json.dumps(i) for i in items):
            found = items
            break
    cache[ds_id] = found
    return found


def fn_to_row(fn, via, calc_id=""):
    return {"id": str(fn.get("id", calc_id)), "name": str(pick(fn, NAME_KEYS) or ""),
            "expression": pick(fn, EXPR_KEYS) or "", "scope": "resolved", "used_via": via}



# --------------------------------------------------------------------------
# Legacy-id route: card gives legacyId ("calculation_<uuid>") + a name.
#   1) POST functions/search with that name  (read-only search)
#   2) pick the result whose legacyId == the card's id
#   3) GET functions/template/<numeric id> to read the full definition
# --------------------------------------------------------------------------
NAME_LIKE = ("name", "columnName", "column", "alias", "label", "title", "text")


def find_calc_names(card_json):
    """calc id -> set of names found next to it on the card."""
    out = defaultdict(set)
    for node in walk(card_json):
        if not isinstance(node, dict):
            continue
        calcs = {str(v) for v in node.values()
                 if isinstance(v, str) and CALC_RE.fullmatch(v)}
        if not calcs:
            continue
        names = {str(node[k]).strip() for k in NAME_LIKE
                 if isinstance(node.get(k), str) and node[k].strip()
                 and not CALC_RE.fullmatch(node[k].strip())}
        for c in calcs:
            out[c] |= names
    return out


def _same(a, b):
    return str(a).strip().lower() == str(b).strip().lower()


def resolve_by_legacy(cli, calc, names, cache, search_cache):
    """Return a formula row for legacy id `calc`, or None."""
    if calc in cache:
        return cache[calc]
    row = None
    for name in sorted(names):
        if name not in search_cache:
            res = []
            for filters in ([], [{"field": "notStatus", "value": ["HIDDEN"]}]):
                st, data = cli.search_functions(
                    {"name": name, "filters": filters, "limit": 100, "offset": 0})
                res = _items_from_search(data) if st == 200 else []
                if res:
                    break
            search_cache[name] = res
        match = None
        for item in search_cache[name]:
            if isinstance(item, dict) and (
                    _same(item.get("legacyId", ""), calc) or
                    any(_same(v, calc) for v in item.values() if isinstance(v, str))):
                match = item
                break
        if not match:
            continue
        numeric = match.get("id")
        expr, full = pick(match, EXPR_KEYS), match
        if numeric is not None:                       # confirm via its numeric id
            st, tpl = cli.get(TEMPLATE_ENDPOINT.format(id=numeric))
            if st == 200 and isinstance(tpl, dict):
                full = tpl
                expr = pick(tpl, EXPR_KEYS) or expr
        if expr:
            row = {"id": str(numeric if numeric is not None else calc),
                   "name": str(pick(full, NAME_KEYS) or name), "expression": expr,
                   "scope": "legacyId=" + calc,
                   "used_via": "resolved: search by name -> legacyId match -> template/<id>"}
            break
    cache[calc] = row
    return row



# --------------------------------------------------------------------------
# Dataset-first route: collect every dataset used by the app's cards, read each
# dataset's info (GET), pull out the calculations (they carry a legacyId), and
# match those legacy ids against the ones found on the cards.
# --------------------------------------------------------------------------
DATASET_ENDPOINTS = [
    ("/api/data/v3/datasources/{id}", {"includeAllDetails": "true"}),
    ("/api/data/v3/datasources/{id}", {}),
    ("/api/data/v2/datasources/{id}", {}),
    ("/api/query/v1/datasources/{id}/schema/indexed", {"includeHidden": "true"}),
    ("/api/query/v1/datasources/{id}/schema", {}),
]
LEGACY_KEYS = ("legacyId", "legacy_id", "calculation_id", "calculationId")


def extract_calc_records(obj):
    """dicts that carry a calculation legacy id -> {legacy_id_lower: record}"""
    out = {}
    for node in walk(obj):
        if not isinstance(node, dict):
            continue
        legacy = None
        for k in LEGACY_KEYS + ("id",):
            v = node.get(k)
            if isinstance(v, str) and CALC_RE.fullmatch(v.strip()):
                legacy = v.strip()
                break
        if legacy:
            out.setdefault(legacy.lower(), node)
    return out


def load_dataset_calcs(cli, ds_id, verbose=True):
    """Return {legacy_lower: record} for one dataset, trying each endpoint until one has calcs."""
    for path, params in DATASET_ENDPOINTS:
        st, data = cli.get(path.format(id=ds_id), fill(params, ds_id))
        recs = extract_calc_records(data) if (st == 200 and data) else {}
        if recs:
            if verbose:
                print(f"    dataset {ds_id}: {len(recs)} calculations via {path}")
            return recs
    # last resort: beast mode search filtered by dataset (read-only POST)
    cache = {}
    items = fetch_functions_for_dataset(cli, ds_id, cache)
    recs = {}
    for it in items:
        recs.update(extract_calc_records(it))
    if verbose:
        print(f"    dataset {ds_id}: {len(recs)} calculations via functions/search"
              if recs else f"    dataset {ds_id}: no calculations found")
    return recs


def row_from_record(cli, rec, legacy, template_cache):
    """Build a formula row from a calculation record; read its template by numeric id if needed."""
    expr = pick(rec, EXPR_KEYS)
    full = rec
    num = rec.get("id")
    if (not expr) and is_id(num) or (num is not None and str(num).isdigit()):
        if str(num) not in template_cache:
            st, tpl = cli.get(TEMPLATE_ENDPOINT.format(id=num))
            template_cache[str(num)] = tpl if st == 200 and isinstance(tpl, dict) else None
        tpl = template_cache[str(num)]
        if tpl:
            full = tpl
            expr = pick(tpl, EXPR_KEYS) or expr
    if not expr:
        return None
    return {"id": str(num if num is not None else legacy),
            "name": str(pick(full, NAME_KEYS) or pick(rec, NAME_KEYS) or ""),
            "expression": expr, "scope": "legacyId=" + legacy,
            "used_via": "matched card legacyId to dataset calculation"}


def probe_dataset(cli, ds_id):
    print(f"Probing dataset {ds_id} (read-only)\n")
    for path, params in DATASET_ENDPOINTS:
        st, data = cli.get(path.format(id=ds_id), fill(params, ds_id))
        keys = list(data.keys())[:12] if isinstance(data, dict) else (
            f"list[{len(data)}]" if isinstance(data, list) else None)
        recs = extract_calc_records(data) if data else {}
        print(f"  {st}  {path.format(id=ds_id)}  top-level: {keys}  calculations with legacyId: {len(recs)}")
        for k in list(recs)[:3]:
            print(f"       e.g. {k} -> keys {list(recs[k].keys())[:10]}")



# --------------------------------------------------------------------------
# v2 card route: the card JSON has a "functions" parameter listing the beast
# modes the card uses (by id). Read each one with GET functions/template/<id>.
# --------------------------------------------------------------------------
def find_function_refs(card_json):
    """Entries of every 'functions' key on the card: dicts or bare ids."""
    refs, seen = [], set()
    for node in walk(card_json):
        if isinstance(node, dict):
            v = node.get("functions")
            if isinstance(v, dict):
                items = []
                for k, val in v.items():
                    if isinstance(val, dict):
                        val = dict(val)
                        val.setdefault("id", k)
                        items.append(val)
                    else:
                        items.append(k)
            elif isinstance(v, list):
                items = v
            else:
                continue
            for it in items:
                key = json.dumps(it, sort_keys=True, default=str)
                if key not in seen and isinstance(it, (dict, str, int)):
                    seen.add(key)
                    refs.append(it)
    return refs


def row_from_function_ref(cli, ref, template_cache):
    if isinstance(ref, dict):
        rec = ref
    elif str(ref).isdigit():
        rec = {"id": ref}
    else:
        rec = {"legacyId": str(ref)} if CALC_RE.fullmatch(str(ref)) else {}
    legacy = ""
    for k in LEGACY_KEYS:
        if isinstance(rec.get(k), str):
            legacy = rec[k]
            break
    if not rec or (not pick(rec, EXPR_KEYS) and not str(rec.get("id", "")).isdigit()):
        return None
    row = row_from_record(cli, rec, legacy or str(rec.get("id", "")), template_cache)
    if row:
        row["used_via"] = "card 'functions' parameter -> functions/template/<id>"
        row["legacy"] = legacy
    return row


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Read-only: list USED beast modes on all cards of a Domo app.")
    ap.add_argument("--instance", help="e.g. mycompany  (or mycompany.domo.com). Prompted if omitted")
    ap.add_argument("--app-id", help="App Studio app id (number in the app URL). Prompted if omitted")
    ap.add_argument("--page-ids", help="Comma-separated page/view ids; skips app discovery")
    ap.add_argument("--probe-dataset", metavar="DATASET_ID", help="Test dataset endpoints for one dataset and exit")
    ap.add_argument("--probe", metavar="CARD_ID", help="Test card endpoints for one card and exit")
    ap.add_argument("--out", default="domo_formulas_out", help="Output folder (local)")
    ap.add_argument("--dump-raw", action="store_true", help="Save raw JSON responses locally for debugging")
    ap.add_argument("--delay", type=float, default=0.25, help="Seconds between calls")
    ap.add_argument("--no-resolve", action="store_true",
                    help="Do not call functions/template for beast modes referenced by id only")
    ap.add_argument("--include-unused", action="store_true",
                    help="Also output formulas defined on a card but not used (flagged)")
    args = ap.parse_args()

    # Interactive prompts for anything not supplied as an argument / env var
    instance = (args.instance or os.environ.get("DOMO_INSTANCE") or "").strip()
    if not instance:
        instance = input("Domo domain (e.g. mycompany  or  mycompany.domo.com): ").strip()
    instance = re.sub(r"^https?://", "", instance).split("/")[0]
    if not instance:
        sys.exit("No domain provided.")

    cookie = os.environ.get("DOMO_COOKIE") or getpass.getpass("Paste Domo Cookie header (hidden): ")
    if not cookie.strip():
        sys.exit("No cookie provided.")

    if not args.probe and not args.probe_dataset and not args.page_ids:
        app_id = (args.app_id or "").strip()
        if not app_id:
            app_id = input("App ID to document (number in the app URL): ").strip()
        m = re.search(r"(\d{4,})", app_id)   # accept a pasted URL too
        if not m:
            sys.exit("No valid app ID provided.")
        args.app_id = m.group(1)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cli = ReadOnlyClient(instance, cookie, args.delay,
                         dump_dir=(out_dir / "raw") if args.dump_raw else None)

    if args.probe_dataset:
        probe_dataset(cli, args.probe_dataset)
        return
    if args.probe:
        probe(cli, args.probe)
        return

    # 1) pages
    pages = [p.strip() for p in args.page_ids.split(",")] if args.page_ids else discover_pages(cli, args.app_id)
    if not pages:
        sys.exit("No pages found. Cookie expired? Check --app-id, or pass --page-ids "
                 "(page ids are in each page's URL). Use --dump-raw to inspect responses.")
    print(f"Pages/subpages found: {len(pages)}")

    # 2) cards per page
    card_pages = defaultdict(list)
    for p in pages:
        for c in discover_cards(cli, p):
            card_pages[c].append(p)
    print(f"Unique cards found: {len(card_pages)}")

    # 3a) Beast Mode Manager route (all beast modes, with the cards they are linked to)
    print("Loading beast modes from the Beast Mode Manager search (read-only)...")
    all_fns = fetch_all_functions(cli)
    print(f"  beast modes loaded: {len(all_fns)}")
    linked = functions_by_card(all_fns, set(card_pages))
    fn_index = index_functions(all_fns)
    ds_cache = {}
    legacy_cache, search_cache = {}, {}

    # 3b) fetch every card once, then read every dataset the cards use
    print("Fetching card definitions...")
    card_data = {cid: fetch_card(cli, cid) for cid in card_pages}
    all_ds = set()
    for d in card_data.values():
        if d:
            all_ds |= find_dataset_ids(d)
    print(f"Datasets used by the app: {len(all_ds)}")
    template_cache = {}
    legacy_index = {}
    for ds in sorted(all_ds):
        legacy_index.update(load_dataset_calcs(cli, ds))
    print(f"  calculations found across datasets: {len(legacy_index)}")

    # 3c) per-card resolution
    rows = []
    for n, (cid, plist) in enumerate(card_pages.items(), 1):
        data = card_data.get(cid)
        title = guess_title(data, cid) if data else ""
        used, unused, defined = [], [], []
        calc_ids = set()
        if data:
            defined = find_formulas(data)
            used, unused = used_formulas(data, defined)       # formulas embedded in the card
            calc_ids = find_calc_ids(strip_formula_blocks(data))
            for ref in find_function_refs(data):               # v2 'functions' parameter
                frow = row_from_function_ref(cli, ref, template_cache)
                if frow and frow["id"] not in {f["id"] for f in used}:
                    used.append(frow)
            have_ids = {f["id"] for f in used} | {f.get("legacy", "") for f in used}
            have_ids |= {f.get("scope", "").replace("legacyId=", "") for f in used}
            have_exprs = {f["expression"] for f in used}
            ds_ids = find_dataset_ids(data)
            calc_names = find_calc_names(data)
            for calc in sorted(calc_ids - have_ids):
                rec = legacy_index.get(calc.lower())
                if rec is not None:
                    row = row_from_record(cli, rec, calc, template_cache)
                    if row:
                        used.append(row)
                        continue
                row = resolve_by_legacy(cli, calc, calc_names.get(calc, set()),
                                        legacy_cache, search_cache)
                if row:
                    used.append(row)
                    continue
                fn = fn_index.get(calc)
                if fn is None:                                # ask per dataset
                    for ds in ds_ids:
                        extra = fetch_functions_for_dataset(cli, ds, ds_cache)
                        if extra:
                            fn_index.update({k: v for k, v in index_functions(extra).items()
                                             if k not in fn_index})
                    fn = fn_index.get(calc)
                if fn is None and calc.isdigit() and not args.no_resolve:
                    got = resolve_templates(cli, [calc], template_cache)
                    if got:
                        used += got
                        continue
                if fn is not None and pick(fn, EXPR_KEYS):
                    if pick(fn, EXPR_KEYS) not in have_exprs:
                        used.append(fn_to_row(fn, f"resolved from card reference {calc}", calc))
                else:
                    used.append({"id": calc, "name": "", "expression": "UNRESOLVED",
                                 "scope": "", "used_via": "id found on card, formula not found"})
        # merge in the Beast Mode Manager links (dedupe by id or name+expression)
        have = {(f["id"] or f["name"], f["expression"]) for f in used}
        for f in linked.get(cid, []):
            if (f["id"] or f["name"], f["expression"]) not in have:
                used.append(f)
        if not data:
            print(f"  [{n}/{len(card_pages)}] card {cid}: could not fetch definition", file=sys.stderr)
        elif not calc_ids and not defined:
            print(f"  card {cid}: no calculation ids or formulas found in card JSON "
                  f"(use --dump-raw to inspect)", file=sys.stderr)
        print(f"  [{n}/{len(card_pages)}] {cid} '{title}': {len(used)} used"
              f" / {len(defined)} defined")
        for f in used:
            rows.append(dict(card_id=cid, card_title=title, page_ids="|".join(plist),
                             formula_name=f["name"], formula_id=f["id"],
                             expression=f["expression"], scope=f.get("scope", ""),
                             status="USED", used_via=f.get("used_via", "")))
        if args.include_unused:
            for f in unused:
                rows.append(dict(card_id=cid, card_title=title, page_ids="|".join(plist),
                                 formula_name=f["name"], formula_id=f["id"],
                                 expression=f["expression"], scope=f.get("scope", ""),
                                 status="DEFINED_NOT_USED", used_via=""))

    # 4) outputs (local files only)
    fields = ["card_id", "card_title", "page_ids", "formula_name", "formula_id",
              "expression", "scope", "status", "used_via"]
    with open(out_dir / "formulas_by_card.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    # unique glossary view: same name + same expression => one entry
    uniq = {}
    for r in rows:
        if r["status"] != "USED":
            continue
        key = (r["formula_name"].strip().lower(), re.sub(r"\s+", " ", r["expression"]).strip())
        u = uniq.setdefault(key, dict(formula_name=r["formula_name"], expression=r["expression"],
                                      card_count=0, cards=[]))
        u["card_count"] += 1
        u["cards"].append(f'{r["card_id"]}:{r["card_title"]}')
    names = defaultdict(set)
    for (name, expr) in uniq:
        names[name].add(expr)
    with open(out_dir / "glossary_unique.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["formula_name", "expression", "used_on_card_count",
                    "same_name_different_formula", "cards"])
        for (name, _), u in sorted(uniq.items()):
            w.writerow([u["formula_name"], u["expression"], u["card_count"],
                        "YES" if len(names[name]) > 1 else "", " | ".join(u["cards"])])
    (out_dir / "formulas_by_card.json").write_text(
        json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\nDone. {len(rows)} rows, {len(uniq)} unique used formulas.\n"
          f"  {out_dir / 'formulas_by_card.csv'}\n  {out_dir / 'glossary_unique.csv'}")


if __name__ == "__main__":
    main()
