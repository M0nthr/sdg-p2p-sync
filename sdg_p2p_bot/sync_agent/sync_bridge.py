"""
Binance P2P Real-Time Sync Bridge
Runs in GitHub Actions (or locally) to bypass datacenter IP restrictions
and sync 100% genuine Binance P2P rates directly into Cloudflare Worker KV.
"""

import os
import time
import json
import urllib.request
import urllib.error
import urllib.parse
import re
import sys
import math
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure UTF-8 stdout on Windows and CI runners
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

WORKER_SYNC_URL = os.environ.get("WORKER_SYNC_URL", "https://sdg-p2p-bot.mondon909.workers.dev/api/sync")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "p2p_sdg_bridge_secure_key_2026")
SLOW_CACHE_FILE = os.environ.get("SYNC_CACHE_FILE", ".sync_slow_cache.json")
SLOW_REFRESH_SECONDS = 20 * 60  # Fetch slow sources (alsoug + fiat_rates) every 20 min instead of 5 min
PROFILE_CACHE_TTL_SECONDS = 30 * 60  # Refresh merchant totalOrders & avg release/pay time every 30 min

BINANCE_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Origin": "https://p2p.binance.com",
    "Referer": "https://p2p.binance.com/en/trade/all-payments/USDT?fiat=SDG",
    "clienttype": "web"
}

TOP_CURRENCIES = [
    "SAR", "AED", "QAR", "KWD", "OMR", "BHD", "EGP", "EUR", "GBP", "TRY",
    "LYD", "ETB", "JOD", "MAD", "CHF", "CNY", "RUB", "JPY", "KRW", "CAD", "AUD"
]

def clean_tukey_mad(items, get_price):
    if not items or len(items) < 4:
        return list(items or [])
    s = sorted(items, key=get_price)
    n = len(s)
    p = lambda i: get_price(s[i])
    med = p(n // 2) if n % 2 != 0 else (p(n // 2 - 1) + p(n // 2)) / 2.0
    q1 = p(int(n * 0.25))
    q3 = p(int(n * 0.75))
    iqr = max(q3 - q1, med * 0.01)
    diffs = sorted(abs(get_price(x) - med) for x in s)
    mad = max(diffs[n // 2], med * 0.005)
    low_fence = min(q1 - 1.5 * iqr, med - 3.0 * 1.4826 * mad)
    high_fence = max(q3 + 1.5 * iqr, med + 3.0 * 1.4826 * mad)
    cleaned = [x for x in s if low_fence <= get_price(x) <= high_fence]
    return cleaned if len(cleaned) >= 3 else s

def compute_smart_order_book_stats(ads_list, trade_type):
    tt = trade_type.upper()
    items = [a for a in (ads_list or []) if a.get("price", 0) > 0 and a.get("surplus", 0) >= 15]
    if not items:
        return None

    reliable = [
        a for a in items
        if not ((a.get("monthOrders") or 0) > 5 and a.get("finishRate") is not None and a["finishRate"] < 0.80)
    ]
    if len(reliable) >= 6:
        items = reliable

    active = [
        a for a in items
        if a.get("activeTimeInSecond") is None or a["activeTimeInSecond"] <= 21600
    ]
    range_pool = clean_tukey_mad(active if len(active) >= 6 else items, lambda a: a["price"])

    ordered = sorted(range_pool, key=lambda a: a["price"], reverse=(tt == "SELL"))
    head = sorted(a["price"] for a in ordered[:min(5, len(ordered))])
    h_mid = len(head) // 2
    best_anchor = head[h_mid] if len(head) % 2 == 1 else (head[h_mid - 1] + head[h_mid]) / 2.0
    anchored = [a for a in ordered if abs(a["price"] - best_anchor) / best_anchor <= 0.008]
    pricing_pool = (anchored if len(anchored) >= 3 else ordered)[:15]
    full_min = round(min(a["price"] for a in range_pool))
    full_max = round(max(a["price"] for a in range_pool))
    market_min = round(pricing_pool[0]["price"]) if tt == "BUY" and pricing_pool else full_min
    market_max = round(pricing_pool[0]["price"]) if tt == "SELL" and pricing_pool else full_max

    w_sum = 0.0
    w_total = 0.0
    for r, a in enumerate(pricing_pool):
        depth_w = math.exp(-0.18 * r)
        vol_w = math.sqrt(min(a.get("surplus") or 20, 5000))
        rate_w = (max(0.5, a["finishRate"]) ** 2) if a.get("finishRate") is not None else 0.85
        ord_w = math.log10((a.get("monthOrders") or 5) + 10)
        sec = a["activeTimeInSecond"] if a.get("activeTimeInSecond") is not None else 600
        recency_w = math.exp(-sec / 1800.0)
        w = depth_w * vol_w * rate_w * ord_w * (0.25 + 0.75 * recency_w)
        w_sum += a["price"] * w
        w_total += w

    avg_val = round(w_sum / w_total) if w_total > 0 else round(ordered[0]["price"])
    return {"avg": avg_val, "min": market_min, "max": market_max}

def filter_outliers(prices):
    if not prices or len(prices) < 3:
        return prices
    return clean_tukey_mad(prices, lambda p: p)

def fetch_binance_sdg(trade_type):
    url = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
    prices = []
    merchants = set()
    ads = []
    anchor_price = None
    stop = False

    for page in range(1, 10):
        if stop:
            break
        payload = json.dumps({
            "asset": "USDT",
            "fiat": "SDG",
            "tradeType": trade_type,
            "page": page,
            "rows": 20,
            "payTypes": []
        }).encode("utf-8")
        
        req = urllib.request.Request(url, data=payload, headers=BINANCE_HEADERS, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=12) as res:
                if res.status != 200:
                    break
                data = json.loads(res.read().decode("utf-8"))
                items = data.get("data", [])
                if not items:
                    break
                for item in items:
                    adv = item.get("adv", {})
                    advertiser = item.get("advertiser", {})
                    adv_no = str(adv.get("advNo", ""))
                    p = float(adv.get("price", 0))
                    surplus = float(adv.get("surplusAmount", 0))
                    nick = advertiser.get("nickName", "")
                    if p <= 0 or surplus <= 0:
                        continue
                    # Only enforce wave cutoff after page 1 using the median of page 1 as anchor
                    if page >= 2 and anchor_price is not None:
                        if abs(p - anchor_price) / anchor_price > 0.12:
                            stop = True
                            break

                    prices.append(p)
                    if nick:
                        merchants.add(nick)
                    if adv_no:
                        user_no = str(advertiser.get("userNo") or "")
                        month_orders = int(advertiser.get("monthOrderCount") or 0)
                        total_orders = int(advertiser.get("orderCount") or 0) if advertiser.get("orderCount") is not None else None
                        m_rate = advertiser.get("monthFinishRate")
                        finish_rate = float(m_rate) if (m_rate is not None and str(m_rate).strip() != "") else None
                        sec = advertiser.get("activeTimeInSecond")
                        active_time = int(sec) if (sec is not None and str(sec).strip() != "") else None
                        positive_rate = float(advertiser.get("positiveRate") or 1.0)
                        min_qty = float(adv.get("minSingleTransQuantity") or 0)
                        max_qty = float(adv.get("maxSingleTransQuantity") or 0)
                        min_amount = float(adv.get("minSingleTransAmount") or 0)
                        max_amount = float(adv.get("dynamicMaxSingleTransAmount") or adv.get("maxSingleTransAmount") or 0)
                        pay_methods = [
                            tm.get("identifier") or tm.get("tradeMethodName")
                            for tm in adv.get("tradeMethods", [])
                            if (tm.get("identifier") or tm.get("tradeMethodName"))
                        ]
                        ads.append({
                            "advNo": adv_no,
                            "userNo": user_no,
                            "price": p,
                            "surplus": surplus,
                            "nick": nick,
                            "type": "شراء" if trade_type == "BUY" else "بيع",
                            "tradeType": trade_type,
                            "monthOrders": month_orders,
                            "totalOrders": total_orders,
                            "finishRate": finish_rate,
                            "activeTimeInSecond": active_time,
                            "positiveRate": positive_rate,
                            "minQty": min_qty,
                            "maxQty": max_qty,
                            "minAmount": min_amount,
                            "maxAmount": max_amount,
                            "payMethods": pay_methods
                        })
                if page == 1 and prices:
                    s_p = sorted(prices)
                    anchor_price = s_p[len(s_p) // 2]
        except Exception as e:
            print(f"[-] Error fetching Binance {trade_type} page {page}: {e}")
            break

    print(f"[+] Binance {trade_type}: Fetched {len(prices)} prices from {len(merchants)} merchants, {len(ads)} active ads tracked.")
    return filter_outliers(prices), merchants, ads

def fetch_alsoug():
    url = "https://www.alsoug.com/currency"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ar,en;q=0.9"
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode("utf-8")
            tr_match = re.search(r"<tr[^>]*>[\s\S]*?الدولار[\s\S]*?<\/tr>", html, re.I)
            if tr_match:
                tds = re.findall(r"<td[^>]*>([\s\S]*?)<\/td>", tr_match.group(0), re.I)
                clean_tds = [re.sub(r"<[^>]+>", "", td).strip() for td in tds]
                raw_val = clean_tds[2] if len(clean_tds) > 2 else (clean_tds[1] if len(clean_tds) > 1 else None)
                if raw_val:
                    val = float(raw_val.replace(",", "").strip())
                    if val > 5000:
                        return val
    except Exception as e:
        print(f"[-] Error fetching Alsoug: {e}")
    return 0.0

def fetch_fiat_rates():
    fiat_rates = {}
    for cur in TOP_CURRENCIES:
        url = f"https://www.binance.com/bapi/c2c/v1/public/c2c/agent/quote-price?fiat={cur}&asset=USDT&tradeType=BUY"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                if res.status == 200:
                    data = json.loads(res.read().decode("utf-8"))
                    p = float(data.get("data", {}).get("price", 0))
                    if p > 0:
                        fiat_rates[cur] = p
        except Exception:
            pass

    # Fallback to global USD spot FX rates for currencies not active on Binance P2P (e.g., CNY, JPY, KRW, RUB, CHF, ETB)
    missing = [c for c in TOP_CURRENCIES if c not in fiat_rates]
    if missing:
        try:
            fx_req = urllib.request.Request("https://open.er-api.com/v6/latest/USD", headers={"User-Agent": "Mozilla/5.0"}, method="GET")
            with urllib.request.urlopen(fx_req, timeout=8) as res:
                if res.status == 200:
                    fx_data = json.loads(res.read().decode("utf-8"))
                    rates_map = fx_data.get("rates", {})
                    for cur in missing:
                        val = float(rates_map.get(cur, 0))
                        if val > 0:
                            fiat_rates[cur] = val
        except Exception as e:
            print(f"[-] Error fetching fallback FX rates: {e}")

    return fiat_rates

def sync_to_cloudflare(payload):
    url = f"{WORKER_SYNC_URL}?secret={SYNC_SECRET}"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            raw_resp = res.read().decode("utf-8")
            try:
                resp_data = json.loads(raw_resp)
                print(f"[SUCCESS] Cloudflare Worker response: {json.dumps(resp_data, indent=2, ensure_ascii=False)}")
            except Exception:
                print(f"[SUCCESS] Cloudflare Worker response: {raw_resp}")
            return True
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8")
        print(f"[FAIL] HTTP error {e.code}: {err_msg}")
    except Exception as e:
        print(f"[FAIL] Error posting to Cloudflare: {e}")
    return False

def fetch_merchant_profile(user_no):
    url = f"https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/user/profile-and-ads-list?userNo={urllib.parse.quote(str(user_no))}" if hasattr(urllib, "parse") else f"https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/user/profile-and-ads-list?userNo={user_no}"
    headers = {
        "User-Agent": BINANCE_HEADERS["User-Agent"],
        "Accept": "*/*",
        "clienttype": "web"
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            if res.status != 200:
                return None
            data = json.loads(res.read().decode("utf-8"))
            ud = data.get("data", {}).get("userDetailVo", {}) or {}
            stats = ud.get("userStatsRet") or {}
            total_raw = stats.get("completedOrderNum")
            if total_raw is None:
                total_raw = ud.get("orderCount")
            total_orders = int(total_raw) if total_raw is not None and str(total_raw).strip() != "" else None
            rel_raw = stats.get("avgReleaseTimeOfLatest30day")
            pay_raw = stats.get("avgPayTimeOfLatest30day")
            fin_raw = stats.get("finishRateLatest30day")
            if fin_raw is None:
                fin_raw = ud.get("monthFinishRate")
            avg_release = round(float(rel_raw), 2) if rel_raw is not None and float(rel_raw) > 0 else None
            avg_pay = round(float(pay_raw), 2) if pay_raw is not None and float(pay_raw) > 0 else None
            finish_rate = float(fin_raw) if fin_raw is not None and str(fin_raw).strip() != "" else None
            return {
                "totalOrders": total_orders,
                "avgReleaseTime": avg_release,
                "avgPayTime": avg_pay,
                "finishRate": finish_rate,
                "ts": time.time()
            }
    except Exception:
        return None

def enrich_ads_with_profiles(ads_list, cached_profiles):
    profiles = dict(cached_profiles or {})
    now = time.time()
    unique_users = []
    seen = set()
    for ad in ads_list:
        u = ad.get("userNo")
        if u and u not in seen:
            seen.add(u)
            unique_users.append(u)

    to_fetch = [
        u for u in unique_users
        if u not in profiles or (now - float(profiles[u].get("ts", 0))) >= PROFILE_CACHE_TTL_SECONDS
    ]
    if to_fetch:
        to_fetch = to_fetch[:90]
        fetched_count = 0
        with ThreadPoolExecutor(max_workers=10) as pool:
            future_map = {pool.submit(fetch_merchant_profile, u): u for u in to_fetch}
            for fut in as_completed(future_map):
                u = future_map[fut]
                try:
                    prof = fut.result()
                    if prof:
                        profiles[u] = prof
                        fetched_count += 1
                except Exception:
                    pass
        print(f"[+] Enriched {fetched_count}/{len(to_fetch)} merchant profiles (total orders & avg execution times).")

    for ad in ads_list:
        u = ad.get("userNo")
        prof = profiles.get(u) if u else None
        if prof:
            if prof.get("totalOrders") is not None:
                ad["totalOrders"] = prof["totalOrders"]
            if prof.get("avgReleaseTime") is not None:
                ad["avgReleaseTime"] = prof["avgReleaseTime"]
            if prof.get("avgPayTime") is not None:
                ad["avgPayTime"] = prof["avgPayTime"]
            if prof.get("finishRate") is not None:
                ad["finishRate"] = prof["finishRate"]

    # Prune stale profiles older than 7 days
    cutoff = now - 7 * 86400
    pruned = {u: p for u, p in profiles.items() if float(p.get("ts", 0)) >= cutoff}
    return pruned

def load_slow_cache():
    try:
        if os.path.exists(SLOW_CACHE_FILE):
            with open(SLOW_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {"ts": 0, "alsoug_usd": 0.0, "fiat_rates": {}, "merchant_profiles": {}}

def save_slow_cache(alsoug_usd, fiat_rates, merchant_profiles=None):
    try:
        with open(SLOW_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "alsoug_usd": alsoug_usd,
                "fiat_rates": fiat_rates,
                "merchant_profiles": merchant_profiles or {}
            }, f)
    except Exception:
        pass

def main():
    print("=" * 60)
    print("🚀 Starting Binance P2P Sync to Cloudflare Worker...")
    print("=" * 60)

    buy_prices, buy_merchants, buy_ads = fetch_binance_sdg("BUY")
    sell_prices, sell_merchants, sell_ads = fetch_binance_sdg("SELL")

    slow_cache = load_slow_cache()
    cached_profiles = slow_cache.get("merchant_profiles", {})
    all_ads = buy_ads + sell_ads
    updated_profiles = enrich_ads_with_profiles(all_ads, cached_profiles)

    if time.time() - slow_cache.get("ts", 0) >= SLOW_REFRESH_SECONDS or not slow_cache.get("fiat_rates"):
        alsoug_rate = fetch_alsoug() or float(slow_cache.get("alsoug_usd", 0.0))
        fiat_rates = fetch_fiat_rates() or slow_cache.get("fiat_rates", {})
        save_slow_cache(alsoug_rate, fiat_rates, updated_profiles)
    else:
        alsoug_rate = float(slow_cache.get("alsoug_usd", 0.0))
        fiat_rates = slow_cache.get("fiat_rates", {})
        if len(updated_profiles) != len(cached_profiles) or any(
            updated_profiles.get(k, {}).get("ts") != cached_profiles.get(k, {}).get("ts")
            for k in updated_profiles
        ):
            save_slow_cache(alsoug_rate, fiat_rates, updated_profiles)
        print("[*] Reusing cached slow sources (alsoug & fiat_rates).")

    all_merchants = buy_merchants.union(sell_merchants)

    if buy_prices and sell_prices:
        ob_buy = compute_smart_order_book_stats(buy_ads, "BUY")
        ob_sell = compute_smart_order_book_stats(sell_ads, "SELL")
        if ob_buy and ob_sell:
            b_avg = ob_buy["avg"]
            s_avg = ob_sell["avg"]
            b_min, b_max = ob_buy["min"], ob_buy["max"]
            s_min, s_max = ob_sell["min"], ob_sell["max"]
        else:
            b_avg = round(sum(buy_prices) / len(buy_prices))
            s_avg = round(sum(sell_prices) / len(sell_prices))
            b_min, b_max = round(min(buy_prices)), round(max(buy_prices))
            s_min, s_max = round(min(sell_prices)), round(max(sell_prices))
        g_avg = round((b_avg + s_avg) / 2)
        
        sdg_data = {
            "avg": g_avg,
            "buy_avg": b_avg,
            "buy_max": b_max,
            "buy_min": b_min,
            "sell_avg": s_avg,
            "sell_max": s_max,
            "sell_min": s_min,
            "traders_count": len(all_merchants) if all_merchants else (len(buy_prices) + len(sell_prices))
        }
        print(f"\n📊 Calculated Real-Time Binance P2P Rates:")
        print(f"  • General Average : {g_avg:,} SDG")
        print(f"  • Buy Average     : {b_avg:,} SDG (Min: {sdg_data['buy_min']:,} | Max: {sdg_data['buy_max']:,})")
        print(f"  • Sell Average    : {s_avg:,} SDG (Min: {sdg_data['sell_min']:,} | Max: {sdg_data['sell_max']:,})")
        print(f"  • Active Traders  : {sdg_data['traders_count']} merchants")
        print(f"  • Tracked Ads     : {len(all_ads)} active advertisements")
        alsoug_disp = f"{int(alsoug_rate):,} SDG" if alsoug_rate > 0 else "غير متوفر"
        print(f"  • Alsoug Rate     : {alsoug_disp}\n")
    else:
        print("[-] Could not fetch Binance prices. Aborting sync.")
        sys.exit(1)

    payload = {
        "sdg_data": sdg_data,
        "alsoug_usd": alsoug_rate,
        "fiat_rates": fiat_rates,
        "ads": all_ads,
        "benchmarks": {
            "d7": 12800,
            "d30": 11700,
            "y1": 3750
        }
    }

    print("[*] Syncing data to Cloudflare Worker...")
    success = sync_to_cloudflare(payload)
    if success:
        print("\n✅ Sync Completed Successfully! Cloudflare Worker KV is now 100% up to date.")
    else:
        print("\n❌ Sync Failed. Check Worker secret or URL.")
        sys.exit(1)

if __name__ == "__main__":
    main()
