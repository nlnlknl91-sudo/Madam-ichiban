#!/usr/bin/env python3
"""Madam 이찌방 — 등록된 모든 상품의 현지 재고(품절/재입고)를 확인해 products.json에 반영한다.

GitHub Actions(.github/workflows/stock-sync.yml)가 30분마다 이 스크립트를 돌린다.
피클 티켓을 쓰지 않고 GitHub 서버에서 직접 사이트를 읽는다.

지원하는 사이트
  * Shopify 계열(/products.json, /products/<handle>.js 가 열리는 쇼핑몰) — 호스트별 일괄 조회
  * 그 밖의 일반 쇼핑몰 — 상품 페이지 HTML의 JSON-LD·meta·품절 문구로 판정
어떤 사이트든 products.json의 각 상품 `url`만 있으면 함께 확인한다.

지켜야 하는 규칙
  * 일부 옵션만 품절이면 그 옵션만 soldOut=true. 상품 전체(soldOut)는 모든 옵션이 품절일 때만 막는다.
  * `manual: true`(또는 `stockManual: true`) 상품은 직접 관리하는 값이므로 건드리지 않는다.
  * 403·429·타임아웃·해석 실패가 난 상품은 기존 상태를 그대로 두고 나머지를 계속 확인한다.
  * 실제로 값이 바뀐 상품이 있을 때만 파일을 고친다. (바뀐 상품에만 checkedAt을 남긴다)

사용
  python3 scripts/sync_stock.py                       # ./products.json 갱신
  python3 scripts/sync_stock.py --file site/products.json
  python3 scripts/sync_stock.py --dry-run --verbose   # 파일은 그대로, 결과만 보기
  python3 scripts/sync_stock.py --only p_bb63ag251    # 특정 상품만
종료 코드: 0 정상(변경 있음/없음 모두), 2 파일을 읽지 못하는 등 치명적 실패.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ja,ko;q=0.8,en;q=0.7",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "identity",
}

MAX_HTML_BYTES = 4_000_000
# Shopify 일괄 조회: 사이트 상품이 아주 많아도 페이지 수를 제한해 30분 주기를 넘기지 않는다.
BULK_PAGES = 6
BULK_LIMIT = 250
# 상품 수가 이보다 적은 호스트는 일괄 조회 대신 상품별(.js) 조회가 더 싸다.
BULK_MIN_PRODUCTS = 4

OUT_TOKENS = {"outofstock", "soldout", "discontinued", "out_of_stock", "sold_out", "unavailable"}
IN_TOKENS = {"instock", "preorder", "backorder", "limitedavailability", "onlineonly", "instoreonly"}
OUT_WORDS = (
    "在庫なし", "在庫切れ", "在庫がありません", "品切れ", "完売", "売り切れ", "売切れ", "入荷待ち",
    "SOLD OUT", "Sold Out", "sold out", "OUT OF STOCK", "Out of Stock", "out of stock",
    "품절", "일시 품절", "재고 없음", "판매 종료",
)
IN_WORDS = (
    "在庫あり", "カートに入れる", "購入する", "今すぐ購入", "予約受付",
    "ADD TO CART", "Add to Cart", "add to cart", "재고 있음", "판매중", "바로 구매",
)
# 가짜 양성(false positive)을 줄이려는 문구 — '품절' 안내 배너 등
OUT_NEGATIONS = ("売り切れの際", "在庫切れの場合", "품절 시", "재입고", "入荷しました")

SOLD = True
AVAILABLE = False


# ---------------------------------------------------------------- 유틸

def now_kst() -> str:
    return datetime.now(KST).replace(microsecond=0).isoformat()


def log(msg: str, *, verbose: bool = True) -> None:
    if verbose:
        print(msg, file=sys.stderr, flush=True)


def fetch(url: str, timeout: float, retries: int = 2, max_bytes: int | None = None) -> str:
    """GET 한 번. 429/503은 잠깐 쉬었다 다시. 그 밖의 오류는 그대로 올린다."""
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                enc = resp.headers.get("Content-Encoding", "identity")
                if enc not in ("identity", ""):
                    raise ValueError("지원하지 않는 응답 인코딩: " + enc)
                raw = resp.read(max_bytes or MAX_HTML_BYTES)
            return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 503) and attempt + 1 < retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # 타임아웃, DNS, SSL, 큰 응답 등
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.0)
                continue
            raise
    raise last or RuntimeError("요청 실패")


def norm(text: str) -> str:
    """옵션 이름 비교용 정규화 — 전각/반각, 대괄호, (no.16) 같은 꼬리표, 공백을 없앤다."""
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = re.sub(r"\(\s*no\.?\s*\d+\s*\)", " ", s)
    s = re.sub(r"[\s\[\]{}()<>/·・,，、\-_|]+", "", s)
    return s.strip()


def opt_keys(name: str) -> list[str]:
    """옵션 이름에서 비교 후보 키를 만든다. 'BEIGE (no.41)' → ['beige', 'beigeno41']"""
    full = norm(name)
    base = norm(re.split(r"[(\[]", str(name or ""))[0])
    keys = [k for k in (full, base) if k]
    return keys


def name_matches(option_name: str, candidate: str) -> bool:
    """옵션 이름과 사이트의 옵션 값이 같은 것을 가리키는지."""
    a = opt_keys(option_name)
    b = opt_keys(candidate)
    if not a or not b:
        return False
    for x in a:
        for y in b:
            if x == y:
                return True
            # 'BLACK' vs 'BLACK(NO.15)' 처럼 한쪽이 다른 쪽을 포함 (짧은 쪽이 3자 이상일 때)
            if len(x) >= 3 and len(y) >= 3 and (x in y or y in x):
                return True
    return False


def origin_of(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme or 'https'}://{parts.netloc}"


def handle_of(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    m = re.search(r"/products/([^/?#]+)$", path)
    if m:
        return urllib.parse.unquote(m.group(1))
    return path.rsplit("/", 1)[-1] if path else ""


# ---------------------------------------------------------------- Shopify

def shopify_detect(origin: str, timeout: float) -> tuple[bool, list[dict] | None]:
    """호스트가 Shopify인지 가볍게 확인한다 (상품 1개만 받아 본다)."""
    try:
        data = json.loads(fetch(f"{origin}/products.json?limit=1&page=1", timeout))
    except Exception:
        return False, None
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, list):
        return False, None
    return True, products


def shopify_bulk(origin: str, first_page: list[dict], timeout: float, deadline: float) -> dict[str, list[dict]]:
    """호스트의 /products.json을 필요한 만큼 받아 {handle: variants} 로."""
    out: dict[str, list[dict]] = {}

    def absorb(products: list[dict]) -> int:
        for prod in products:
            handle = str(prod.get("handle") or "").strip()
            variants = prod.get("variants")
            if handle and isinstance(variants, list):
                out[handle] = variants
        return len(products)

    count = absorb(first_page)
    for page in range(2, BULK_PAGES + 1):
        if count < BULK_LIMIT or time.time() > deadline:
            break
        try:
            data = json.loads(fetch(f"{origin}/products.json?limit={BULK_LIMIT}&page={page}", timeout))
        except Exception:
            break
        products = data.get("products") if isinstance(data, dict) else None
        if not products:
            break
        count = absorb(products)
    return out


def shopify_product(origin: str, handle: str, timeout: float) -> list[dict]:
    """/products/<handle>.js — variants[].available 이 들어 있는 상품 단건 조회."""
    data = json.loads(fetch(f"{origin}/products/{urllib.parse.quote(handle)}.js", timeout))
    variants = data.get("variants") if isinstance(data, dict) else None
    if not isinstance(variants, list):
        raise ValueError("상품 정보에서 variants를 찾지 못했습니다")
    return variants


# ---------------------------------------------------------------- 판정

def variant_values(variant: dict) -> list[str]:
    vals = []
    for i in (1, 2, 3):
        v = variant.get(f"option{i}")
        if isinstance(v, str) and v.strip() and v.strip() != "-":
            vals.append(v.strip())
    return vals


def judge_variants(prod: dict, variants: list[dict]) -> dict:
    """Shopify variants 로 상품·옵션 품절을 판정한다.

    돌려주는 값: {"soldOut": bool|None, "colors": {이름: bool}, "sizes": {이름: bool}}
    판정할 수 없는 옵션은 결과에서 빠진다(기존 값 유지).
    """
    usable = []
    for v in variants:
        if not isinstance(v, dict):
            continue
        avail = v.get("available")
        if not isinstance(avail, bool):
            continue
        usable.append((v, avail))
    if not usable:
        return {"soldOut": None, "colors": {}, "sizes": {}}

    options = prod.get("options") if isinstance(prod.get("options"), dict) else {}
    colors = [c for c in (options.get("colors") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()]
    sizes = [s for s in (options.get("sizes") or []) if isinstance(s, dict) and str(s.get("name") or "").strip()]

    def option_states(declared: list[dict]) -> dict[str, bool]:
        states: dict[str, bool] = {}
        for opt in declared:
            name = str(opt.get("name") or "").strip()
            matched = [(v, a) for v, a in usable if any(name_matches(name, val) for val in variant_values(v))]
            if not matched:
                continue  # 사이트에 없는 이름 — 판정하지 않는다
            states[name] = not any(a for _, a in matched)
        return states

    colors_state = option_states(colors)
    sizes_state = option_states(sizes)

    # 상품 전체: 이 페이지가 보여 주는 옵션이 모두 품절일 때만 막는다.
    declared_states = list(colors_state.values()) + list(sizes_state.values())
    if declared_states and len(declared_states) == len(colors) + len(sizes):
        sold_out = all(declared_states)
    else:
        sold_out = not any(a for _, a in usable)
    return {"soldOut": sold_out, "colors": colors_state, "sizes": sizes_state}


def html_availability_tokens(html: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        for m in re.finditer(r'"availability"\s*:\s*"([^"]+)"', raw, re.I):
            tokens.append(m.group(1).strip().rsplit("/", 1)[-1].lower())
    for m in re.finditer(r'itemprop=["\']availability["\'][^>]*?(?:content|href)=["\']([^"\']+)', html, re.I):
        tokens.append(m.group(1).strip().rsplit("/", 1)[-1].lower())
    for m in re.finditer(r'property=["\'](?:og|product):availability["\'][^>]*content=["\']([^"\']+)', html, re.I):
        tokens.append(m.group(1).strip().rsplit("/", 1)[-1].lower())
    return [t for t in tokens if t]


def judge_html(prod: dict, html: str) -> dict:
    """일반 쇼핑몰 상품 페이지 HTML 로 판정한다.

    상품 페이지에 박혀 있는 variant 별 available 값(Shopify 테마·자체 JSON)을 먼저 믿고,
    없으면 JSON-LD/meta 의 availability, 그것도 없으면 품절/구매 가능 문구를 본다.
    옵션별 판정이 확실하지 않은 옵션은 결과에서 빼서 기존 값을 지킨다.
    """
    result: dict = {"soldOut": None, "colors": {}, "sizes": {}}
    if '&quot;' in html or "&#34;" in html:
        html = html_unescape(html)

    option_states: dict[str, dict[str, bool]] = {"colors": {}, "sizes": {}}
    options = prod.get("options") if isinstance(prod.get("options"), dict) else {}
    for group in ("colors", "sizes"):
        for opt in options.get(group) or []:
            if not isinstance(opt, dict):
                continue
            name = str(opt.get("name") or "").strip()
            if not name:
                continue
            state = option_state_in_html(html, name)
            if state is not None:
                option_states[group][name] = state
    result["colors"] = option_states["colors"]
    result["sizes"] = option_states["sizes"]

    # 선언한 옵션을 모두 판정했으면 그걸로 상품 전체를 정한다.
    declared = len(options.get("colors") or []) + len(options.get("sizes") or [])
    known_options = len(option_states["colors"]) + len(option_states["sizes"])
    if declared and known_options == declared:
        result["soldOut"] = all(list(option_states["colors"].values()) + list(option_states["sizes"].values()))
        return result

    tokens = html_availability_tokens(html)
    known = [t for t in tokens if t in IN_TOKENS or t in OUT_TOKENS]
    if known:
        result["soldOut"] = not any(t in IN_TOKENS for t in known)
        return result

    out = any(w in html for w in OUT_WORDS)
    inn = any(w in html for w in IN_WORDS)
    if out and not inn:
        result["soldOut"] = SOLD
    elif inn and not out:
        result["soldOut"] = AVAILABLE
    if result["soldOut"] is None and not known_options:
        raise ValueError("품절 여부를 읽지 못했습니다")
    return result


def html_unescape(text: str) -> str:
    import html as _html
    return _html.unescape(text)


def option_state_in_html(html: str, name: str) -> bool | None:
    """옵션 이름과 함께 적힌 재고 표시로 그 옵션의 품절 여부. 모르면 None."""
    keys = [k for k in opt_keys(name) if len(k) >= 2]
    if not keys:
        return None
    flat = unicodedata.normalize("NFKC", html)
    # 옵션 이름 바로 뒤에 붙은 품절 표시만 믿는다 — 'BLACK (품절)' / 'BLACK 完売' 처럼.
    # 페이지 전체 문구를 넓게 보면 '카트에 넣기'와 '품절'이 함께 있어 엇갈리므로,
    # 확실하지 않으면 None 을 돌려 기존 값을 지킨다.
    # (페이지에 박힌 variant JSON 의 available 값도 객체 경계가 제각각이라 쓰지 않는다.)
    adjacent_out = re.compile(
        r"^[\s:：\-~|/(\[（【]{0,3}(품절|일시품절|完売|売り切れ|売切れ|SOLD\s?OUT|OUT\s?OF\s?STOCK|sold\s?out)",
        re.I,
    )
    for key in keys[:2]:
        for m in re.finditer(re.escape(key), flat, re.I):
            tail = flat[m.end(): m.end() + 40]
            head = flat[max(0, m.start() - 20): m.start()]
            if adjacent_out.match(tail) or re.search(r"(품절|完売|売り切れ|SOLD\s?OUT)\s*[\)\]）】]?\s*$", head, re.I):
                return SOLD
            # <option ... disabled> BLACK </option> 처럼 이름을 감싼 바로 앞 태그에 disabled
            before = flat[max(0, m.start() - 160): m.start()]
            if re.search(r"<(?:option|li|label)[^>]*\bdisabled\b[^>]*>\s*$", before, re.I):
                return SOLD
    return None


# ---------------------------------------------------------------- 상품 하나 확인

def check_product(prod: dict, shopify: dict[str, dict[str, list[dict]]], shopify_hosts: set[str],
                  timeout: float, deadline: float, verbose: bool = False, force_html: bool = False) -> dict:
    url = str(prod.get("url") or "").strip()
    result = {"soldOut": None, "colors": {}, "sizes": {}}
    origin = origin_of(url)
    handle = handle_of(url)

    bulk = shopify.get(origin) or {}
    variants = None
    if force_html:
        bulk, shopify_hosts = {}, set()
    if handle and handle in bulk:
        variants = bulk[handle]
    elif origin in shopify_hosts and handle and time.time() < deadline:
        try:
            variants = shopify_product(origin, handle, timeout)
        except Exception:
            variants = None

    if variants is not None:
        return judge_variants(prod, variants)

    if time.time() > deadline:
        raise TimeoutError("시간이 모자라 확인하지 못했습니다")

    html = fetch(url, timeout)
    result = judge_html(prod, html)
    if verbose:
        log(f"  · 일반 페이지 판정: {prod.get('name')} → soldOut={result['soldOut']}")
    return result


def apply_result(prod: dict, judged: dict) -> list[dict]:
    """판정 결과를 상품 사본에 적용하고, 바뀐 항목 목록을 돌려준다."""
    changes: list[dict] = []
    options = prod.get("options") if isinstance(prod.get("options"), dict) else {}
    for group in ("colors", "sizes"):
        entries = options.get(group) or []
        if not isinstance(entries, list):
            continue
        for opt in entries:
            if not isinstance(opt, dict):
                continue
            name = str(opt.get("name") or "").strip()
            if name not in judged.get(group, {}):
                continue
            new = bool(judged[group][name])
            old = opt.get("soldOut") is True
            if old != new:
                opt["soldOut"] = new
                changes.append({"kind": group, "option": name, "from": old, "to": new})

    if judged.get("soldOut") is not None:
        new = bool(judged["soldOut"])
        old = prod.get("soldOut") is True
        if old != new:
            prod["soldOut"] = new
            changes.append({"kind": "product", "option": "", "from": old, "to": new})
    return changes


# ---------------------------------------------------------------- GitHub 요약

def write_step_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Madam 이찌방 재고 자동 동기화")
    ap.add_argument("--file", default="products.json", help="products.json 경로 (기본: ./products.json)")
    ap.add_argument("--timeout", type=float, default=20.0, help="요청 하나의 타임아웃(초)")
    ap.add_argument("--workers", type=int, default=4, help="동시에 확인할 상품 수")
    ap.add_argument("--budget", type=float, default=240.0, help="전체 확인에 쓸 최대 시간(초)")
    ap.add_argument("--only", action="append", default=[], help="이 id만 확인 (여러 번 사용 가능)")
    ap.add_argument("--dry-run", action="store_true", help="파일을 고치지 않고 결과만 출력")
    ap.add_argument("--force-html", action="store_true",
                    help="Shopify 조회를 건너뛰고 상품 페이지 HTML만으로 판정 (일반몰 확인·점검용)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    started = time.time()
    deadline = started + args.budget

    try:
        with open(args.file, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        print(f"products.json을 읽지 못했습니다: {exc}", file=sys.stderr)
        return 2

    wrapper = None
    if isinstance(data, dict) and isinstance(data.get("products"), list):
        wrapper, products = data, data["products"]
    elif isinstance(data, list):
        products = data
    else:
        print("products.json 형식이 올바르지 않습니다 (배열이어야 함)", file=sys.stderr)
        return 2

    targets, manual, skipped = [], [], []
    for prod in products:
        if not isinstance(prod, dict):
            continue
        pid = str(prod.get("id") or "").strip()
        if args.only and pid not in args.only:
            continue
        if prod.get("manual") is True or prod.get("stockManual") is True:
            manual.append(pid)
            continue
        url = str(prod.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            skipped.append(pid)
            continue
        targets.append(prod)

    log(f"상품 {len(products)}개 · 확인 {len(targets)} · 수동 잠금 {len(manual)} · 주소 없음 {len(skipped)}")

    # 호스트별 Shopify 여부 확인 — 상품이 많은 호스트만 일괄(/products.json), 적으면 개별(.js)
    by_origin: dict[str, list[dict]] = {}
    for prod in targets:
        by_origin.setdefault(origin_of(prod["url"]), []).append(prod)

    shopify: dict[str, dict[str, list[dict]]] = {}
    shopify_hosts: set[str] = set()
    for origin, prods in by_origin.items():
        if args.force_html or time.time() > deadline:
            break
        is_shopify, first = shopify_detect(origin, args.timeout)
        if not is_shopify:
            if args.verbose:
                log(f"  · Shopify 아님: {origin}")
            continue
        shopify_hosts.add(origin)
        if len(prods) >= BULK_MIN_PRODUCTS:
            try:
                first = json.loads(fetch(f"{origin}/products.json?limit={BULK_LIMIT}&page=1", args.timeout))
                first_page = first.get("products") if isinstance(first, dict) else []
            except Exception:
                first_page = []
            shopify[origin] = shopify_bulk(origin, first_page or [], args.timeout, deadline)
            log(f"  · Shopify 일괄: {origin} — {len(shopify[origin])}개 상품 읽음")
        else:
            shopify[origin] = {}
            log(f"  · Shopify 단건: {origin} — {len(prods)}개 상품")

    errors: list[dict] = []
    results: dict[str, dict] = {}

    def work(prod: dict):
        try:
            return prod, check_product(prod, shopify, shopify_hosts, args.timeout, deadline,
                                       args.verbose, args.force_html), ""
        except urllib.error.HTTPError as exc:
            return prod, None, f"HTTP {exc.code}"
        except Exception as exc:
            return prod, None, str(exc)[:160] or exc.__class__.__name__

    if targets:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            for prod, judged, err in pool.map(work, targets):
                pid = str(prod.get("id") or "")
                if judged is None:
                    errors.append({"id": pid, "name": prod.get("name"), "url": prod.get("url"), "reason": err})
                    log(f"  ! 확인 실패: {prod.get('name')} — {err}")
                else:
                    results[pid] = judged

    changed, checked_at = [], now_kst()
    for prod in targets:
        judged = results.get(str(prod.get("id") or ""))
        if not judged:
            continue
        diffs = apply_result(prod, judged)
        if diffs:
            prod["checkedAt"] = checked_at
            changed.append({
                "id": prod.get("id"),
                "name": prod.get("name"),
                "url": prod.get("url"),
                "soldOut": prod.get("soldOut") is True,
                "changes": diffs,
            })

    summary = {
        "checkedAt": now_kst(),
        "products": len(products),
        "checked": len(results),
        "changed": changed,
        "manual": manual,
        "skippedNoUrl": skipped,
        "errors": errors,
        "elapsedSec": round(time.time() - started, 1),
    }

    if changed and not args.dry_run:
        payload = wrapper if wrapper is not None else products
        tmp = args.file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, args.file)

    print(json.dumps(summary, ensure_ascii=False, indent=2))

    lines = [
        f"### 재고 동기화 — {summary['checkedAt']}",
        "",
        f"확인 {summary['checked']}/{len(targets)} · 변경 {len(changed)} · "
        f"수동 잠금 {len(manual)} · 실패 {len(errors)} · {summary['elapsedSec']}초",
    ]
    if changed:
        lines += ["", "| 상품 | 변경 |", "| --- | --- |"]
        for item in changed:
            detail = ", ".join(
                f"{'품절' if c['to'] else '판매'}" + (f" ({c['option']})" if c.get("option") else "")
                for c in item["changes"]
            )
            lines.append(f"| {item['name']} | {detail} |")
    if errors:
        lines += ["", "확인 실패(기존 상태 유지): " + ", ".join(f"{e['name']} ({e['reason']})" for e in errors)]
    write_step_summary(lines)

    # GitHub Actions 화면에 짧게 남긴다 (실행 자체는 초록으로 둔다).
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice::재고 확인 {summary['checked']}/{len(targets)} · 변경 {len(changed)}건")
        for item in changed:
            names = ", ".join(
                f"{c['option'] or '상품 전체'}→{'품절' if c['to'] else '판매'}" for c in item["changes"]
            )
            print(f"::notice::{item['name']}: {names}")
        for err in errors:
            print(f"::warning::{err['name']} 재고를 확인하지 못했습니다 ({err['reason']})")
        if not targets:
            print("::notice::확인할 상품이 없습니다 (모두 수동 잠금이거나 url이 비어 있음).")

    # 데이터 문제는 실패로 만들지 않는다. 스크립트가 죽은 경우만 워크플로가 빨갛게 보이게 한다.
    return 0


if __name__ == "__main__":
    sys.exit(main())
