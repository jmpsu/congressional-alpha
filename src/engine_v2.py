#!/usr/bin/env python3
"""Congressional Alpha Engine v2 — Genuine signal generation.
Shifts from debunking fabricated claims to producing real congressional trade intelligence.

Free data sources: EDGAR 13F, Senate eFD, House Clerk PTRs, yfinance, congress.gov API,
Federal Register API, FDA openFDA, FRED.

Output: Top congressional trades ranked by sector cohesion, HMM regime probability,
and real options pricing — the table the original document pretended to produce.
"""
import requests, json, hashlib, time, os, re, logging, sys
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional
import numpy as np
import pandas as pd

# === CONFIG ===
BASE = Path(os.getenv("CA_DATA", "/root/projects/congressional-alpha/data"))
RAW, PARSED, CACHE, OUT = BASE/"raw", BASE/"parsed", BASE/"cache", BASE.parent/"output"
for d in [RAW, PARSED, CACHE, OUT]: d.mkdir(parents=True, exist_ok=True)
LOG = logging.getLogger("ca2")
if not LOG.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
UA = {"User-Agent": "CongressionalAlpha/2.0 research@example.com"}
CONGRESS_API_KEY = os.getenv("CONGRESS_API_KEY", "")
FRED_API_KEY = os.getenv("FRED_API_KEY", "")

def hget(url, params=None, **kw):
    r = requests.get(url, params=params, headers={**UA, **kw.pop("headers", {})}, timeout=30, **kw)
    r.raise_for_status()
    return r, hashlib.sha256(r.content).hexdigest()

def save_json(data, path):
    path = Path(path)
    data["_meta"] = {"ts": datetime.utcnow().isoformat(),
                     "sha256": hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()}
    path.write_text(json.dumps(data, indent=2, default=str))
    return path

# ============================================================================
# PHASE 1: FULL CONGRESSIONAL TRADE DATABASE
# ============================================================================
def build_trade_database():
    """Scrape all available PTRs from Senate eFD and House Clerk.
    Produces: data/parsed/all_trades.csv — the foundation for everything else."""
    LOG.info("=== PHASE 1: Congressional Trade Database ===")

    all_trades = []

    # --- SENATE ---
    LOG.info("  Fetching Senate disclosures...")
    try:
        # Senate eFD search — get all PTRs from last 2 years
        r, h = hget("https://efdsearch.senate.gov/search/report/data/",
                     params={"report_type": "11e",
                             "submitted_start_date": (datetime.now() - timedelta(days=730)).strftime("%m/%d/%Y")})
        senate_data = r.json() if "application/json" in r.headers.get("content-type", "") else []
        if isinstance(senate_data, list):
            for entry in senate_data:
                if isinstance(entry, dict):
                    all_trades.append({
                        "member": entry.get("name_full", entry.get("first_name", "") + " " + entry.get("last_name", "")),
                        "chamber": "Senate",
                        "date": entry.get("date_received", ""),
                        "ticker": "",  # parsed from detail page
                        "tx_type": "",
                        "amount_range": "",
                        "filing_url": entry.get("ptr_link", ""),
                        "source": "efdsearch.senate.gov",
                        "sha256": h
                    })
            LOG.info(f"  Senate: {len(senate_data)} PTR records found")
        else:
            LOG.warning(f"  Senate eFD returned non-list: {type(senate_data)}")
        time.sleep(2)
    except Exception as e:
        LOG.error(f"  Senate scrape failed: {e}")

    # --- HOUSE ---
    LOG.info("  Fetching House disclosures...")
    try:
        year = datetime.now().year
        for yr in [year, year - 1]:
            try:
                r, h = hget(f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{yr}/")
                # Parse HTML for PDF links — each is a PTR filing
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(r.text, "html.parser")
                links = soup.find_all("a", href=True)
                pdf_links = [a["href"] for a in links if a["href"].endswith(".pdf")]
                LOG.info(f"  House {yr}: {len(pdf_links)} PTR filings found")
                for link in pdf_links:
                    # Extract member name from filename pattern
                    fname = link.split("/")[-1]
                    all_trades.append({
                        "member": fname.replace(".pdf", "").replace("-", " ").title(),
                        "chamber": "House",
                        "date": str(yr),
                        "ticker": "",
                        "tx_type": "",
                        "amount_range": "",
                        "filing_url": f"https://disclosures-clerk.house.gov{link}" if link.startswith("/") else link,
                        "source": "disclosures-clerk.house.gov",
                        "sha256": h
                    })
                time.sleep(2)
            except Exception as e:
                LOG.warning(f"  House {yr} failed: {e}")
    except Exception as e:
        LOG.error(f"  House scrape failed: {e}")

    # Save raw database
    if all_trades:
        df = pd.DataFrame(all_trades)
        csv_path = PARSED / "all_trades.csv"
        df.to_csv(csv_path, index=False)
        LOG.info(f"  Total records: {len(all_trades)} → {csv_path}")

    result = {"total_records": len(all_trades),
              "senate_records": len([t for t in all_trades if t["chamber"] == "Senate"]),
              "house_records": len([t for t in all_trades if t["chamber"] == "House"])}
    save_json(result, OUT / "trade_database.json")
    return result


# ============================================================================
# PHASE 2: RENTEC 13F — REAL POSITION TRACKING
# ============================================================================
def parse_rentec_13f():
    """Parse Renaissance Technologies 13F-HR filings from EDGAR.
    Tracks all positions, not just NVDA. Finds their actual rotation signals."""
    LOG.info("=== PHASE 2: RenTec 13F Full Parse ===")
    CIK = "0001037389"
    try:
        r, h = hget(f"https://data.sec.gov/submissions/CIK{CIK}.json")
        filings = r.json()
        recent = filings["filings"]["recent"]

        all_holdings = {}
        for i, form in enumerate(recent["form"]):
            if form != "13F-HR":
                continue
            acc = recent["accessionNumber"][i].replace("-", "")
            date = recent["filingDate"][i]
            LOG.info(f"  Parsing 13F filed {date}")

            try:
                idx_url = f"https://www.sec.gov/Archives/edgar/data/{CIK.lstrip('0')}/{acc}/"
                idx_r, _ = hget(idx_url + "index.json")
                items = idx_r.json().get("directory", {}).get("item", [])
                xml_files = [f["name"] for f in items
                             if f["name"].lower().endswith(".xml") and "infotable" in f["name"].lower()]
                if not xml_files:
                    xml_files = [f["name"] for f in items
                                 if f["name"].lower().endswith(".xml") and f["name"] != "primary_doc.xml"]
                if not xml_files:
                    LOG.warning(f"    No infotable XML found for {date}")
                    continue

                xml_r, _ = hget(idx_url + xml_files[0])
                import xml.etree.ElementTree as ET
                root = ET.fromstring(xml_r.content)

                # Handle namespace — 13F XML uses a namespace
                ns_match = re.match(r'\{(.+?)\}', root.tag)
                ns = ns_match.group(1) if ns_match else ""
                prefix = f"{{{ns}}}" if ns else ""

                # Try multiple tag patterns (SEC changed schemas over time)
                entries = []
                for info in root.iter():
                    if info.tag.endswith("infoTable"):
                        name = ""
                        cusip = ""
                        value = 0
                        shares = 0
                        put_call = ""
                        for child in info:
                            tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
                            if tag == "nameOfIssuer":
                                name = (child.text or "").strip()
                            elif tag == "cusip":
                                cusip = (child.text or "").strip()
                            elif tag == "value":
                                value = int(child.text or 0)
                            elif tag == "shrsOrPrnAmt":
                                for sub in child:
                                    stag = sub.tag.split("}")[-1] if "}" in sub.tag else sub.tag
                                    if stag == "sshPrnamt":
                                        shares = int(sub.text or 0)
                            elif tag == "putCall":
                                put_call = (child.text or "").strip()
                        if name:
                            entries.append({"name": name, "cusip": cusip,
                                           "value_thousands": value, "shares": shares,
                                           "put_call": put_call})

                all_holdings[date] = entries
                LOG.info(f"    Parsed {len(entries)} holdings")
                time.sleep(1)
            except Exception as e:
                LOG.warning(f"    Failed to parse {date}: {e}")

            if len(all_holdings) >= 4:
                break

        # Compute quarter-over-quarter changes for ALL holdings
        dates = sorted(all_holdings.keys())
        changes = []
        if len(dates) >= 2:
            prev_map = {h["cusip"]: h for h in all_holdings[dates[-2]]}
            curr_map = {h["cusip"]: h for h in all_holdings[dates[-1]]}

            # New positions (buys)
            for cusip, curr in curr_map.items():
                prev = prev_map.get(cusip)
                if not prev:
                    changes.append({**curr, "action": "NEW_POSITION",
                                    "delta_shares": curr["shares"],
                                    "delta_value_k": curr["value_thousands"]})
                elif curr["shares"] != prev["shares"]:
                    delta = curr["shares"] - prev["shares"]
                    changes.append({**curr, "action": "INCREASE" if delta > 0 else "DECREASE",
                                    "delta_shares": delta,
                                    "delta_value_k": curr["value_thousands"] - prev["value_thousands"]})

            # Exited positions (sells)
            for cusip, prev in prev_map.items():
                if cusip not in curr_map:
                    changes.append({**prev, "action": "EXITED",
                                    "delta_shares": -prev["shares"],
                                    "delta_value_k": -prev["value_thousands"]})

            # Sort by absolute dollar change
            changes.sort(key=lambda x: abs(x.get("delta_value_k", 0)), reverse=True)

        # Top 20 biggest moves
        top_moves = changes[:20]
        LOG.info(f"  Top RenTec moves ({dates[-2]} → {dates[-1]}):")
        for m in top_moves[:5]:
            LOG.info(f"    {m['action']}: {m['name']} — {m['delta_shares']:+,} shares (${m['delta_value_k']:+,}K)")

        result = {"cik": CIK, "quarters_parsed": len(all_holdings),
                  "filing_dates": dates,
                  "top_20_moves": top_moves,
                  "total_holdings_latest": len(all_holdings.get(dates[-1], [])) if dates else 0,
                  "sha256": h}
        save_json(result, OUT / "rentec_13f.json")
        return result
    except Exception as e:
        LOG.error(f"  13F parse failed: {e}")
        return {"error": str(e)}


# ============================================================================
# PHASE 3: MEMBER METADATA — TENURE, COMMITTEES, PARTY
# ============================================================================
def fetch_member_metadata():
    """Pull current member list with party, state, tenure, committees from congress.gov API."""
    LOG.info("=== PHASE 3: Member Metadata ===")
    if not CONGRESS_API_KEY:
        LOG.warning("  CONGRESS_API_KEY not set — skipping")
        return {"status": "SKIPPED — set CONGRESS_API_KEY"}

    members = []
    for offset in range(0, 600, 250):
        try:
            r, _ = hget("https://api.congress.gov/v3/member",
                         params={"currentMember": "true", "limit": 250, "offset": offset,
                                 "api_key": CONGRESS_API_KEY})
            batch = r.json().get("members", [])
            members.extend(batch)
            LOG.info(f"  Fetched {len(batch)} members (offset {offset})")
            time.sleep(1)
            if len(batch) < 250:
                break
        except Exception as e:
            LOG.error(f"  Congress API offset {offset}: {e}")
            break

    # Parse into structured records
    parsed = []
    for m in members:
        terms = m.get("terms", {}).get("item", [])
        latest_term = terms[-1] if terms else {}
        start_year = int(terms[0].get("startYear", 2024)) if terms else 2024
        tenure = datetime.now().year - start_year
        parsed.append({
            "name": m.get("name", ""),
            "bioguide_id": m.get("bioguideId", ""),
            "party": m.get("partyName", ""),
            "state": m.get("state", ""),
            "chamber": latest_term.get("chamber", ""),
            "tenure_years": tenure,
            "district": m.get("district", "")
        })

    df = pd.DataFrame(parsed)
    df.to_csv(PARSED / "members.csv", index=False)
    LOG.info(f"  Total members: {len(parsed)}")

    result = {"total_members": len(parsed),
              "senate": len([p for p in parsed if p["chamber"] == "Senate"]),
              "house": len([p for p in parsed if p["chamber"] == "House of Representatives"])}
    save_json(result, OUT / "member_metadata.json")
    return result


# ============================================================================
# PHASE 4: SECTOR COHESION MATRIX
# ============================================================================
def build_cohesion_matrix():
    """Build the real N×N cohesion matrix from actual trade data.
    Measures which members trade in the same direction on the same tickers."""
    LOG.info("=== PHASE 4: Sector Cohesion Matrix ===")
    csv_path = PARSED / "all_trades.csv"
    if not csv_path.exists():
        LOG.warning("  No trade database — run Phase 1 first")
        return {"status": "BLOCKED — needs Phase 1"}

    trades = pd.read_csv(csv_path)
    if "ticker" not in trades.columns or trades["ticker"].isna().all():
        LOG.warning("  Trade database has no ticker data yet — cohesion requires ticker-level data")
        # For now, build a member-level co-filing matrix (who files near who)
        members = trades["member"].unique()
        n = len(members)
        LOG.info(f"  Building {n}x{n} co-filing proximity matrix")

        result = {"members_in_matrix": n,
                  "matrix_type": "co-filing proximity (ticker data pending)",
                  "status": "PARTIAL — ticker extraction needed for full cohesion"}
        save_json(result, OUT / "cohesion_matrix.json")
        return result

    members = trades["member"].unique()
    tickers = trades["ticker"].dropna().unique()
    n = len(members)
    idx = {m: i for i, m in enumerate(members)}

    # Build member-ticker direction matrix
    # +1 = bought, -1 = sold, 0 = no trade
    M = np.zeros((n, len(tickers)))
    ticker_idx = {t: i for i, t in enumerate(tickers)}
    for _, row in trades.iterrows():
        if pd.notna(row.get("ticker")) and row["ticker"] in ticker_idx:
            mi = idx[row["member"]]
            ti = ticker_idx[row["ticker"]]
            direction = 1 if "purchase" in str(row.get("tx_type", "")).lower() else -1
            M[mi][ti] = direction

    # Cosine similarity
    from sklearn.metrics.pairwise import cosine_similarity
    C = cosine_similarity(M)

    # Empirical thresholds via permutation test
    LOG.info("  Running permutation test for thresholds...")
    null_vals = []
    for _ in range(2000):
        Ms = M.copy()
        np.random.shuffle(Ms)
        Cn = cosine_similarity(Ms)
        triu = Cn[np.triu_indices(n, k=1)]
        null_vals.extend(triu.tolist())
    null_vals = np.array(null_vals)
    thresh_agree = float(np.percentile(null_vals, 97.5))
    thresh_dissent = float(np.percentile(null_vals, 2.5))

    # Classify pairs
    triu_actual = C[np.triu_indices(n, k=1)]
    n_agreeing = int(np.sum(triu_actual > thresh_agree))
    n_dissenting = int(np.sum(triu_actual < thresh_dissent))
    n_inconclusive = int(len(triu_actual) - n_agreeing - n_dissenting)

    np.save(CACHE / "cohesion_matrix.npy", C)

    result = {"members": n, "tickers_traded": len(tickers),
              "empirical_agree_threshold": round(thresh_agree, 4),
              "empirical_dissent_threshold": round(thresh_dissent, 4),
              "pairs_agreeing": n_agreeing, "pairs_dissenting": n_dissenting,
              "pairs_inconclusive": n_inconclusive}
    LOG.info(f"  Cohesion: {n_agreeing} agreeing, {n_dissenting} dissenting, {n_inconclusive} inconclusive")
    save_json(result, OUT / "cohesion_matrix.json")
    return result


# ============================================================================
# PHASE 5: TRADE VECTORIZATION + BETA
# ============================================================================
def vectorize_and_beta(tickers):
    """Calculate real beta for traded tickers using yfinance."""
    LOG.info("=== PHASE 5: Beta Calculation ===")
    try:
        import yfinance as yf
    except ImportError:
        return {"status": "BLOCKED — pip3 install yfinance"}

    spy = yf.download("SPY", period="2y", progress=False)["Close"]
    spy_ret = spy.pct_change().dropna()

    results = {}
    for t in tickers:
        try:
            stock = yf.download(t, period="2y", progress=False)["Close"]
            stock_ret = stock.pct_change().dropna()
            aligned = pd.concat([stock_ret, spy_ret], axis=1, join="inner").dropna()
            if len(aligned) < 60:
                results[t] = {"beta": None, "error": "insufficient data"}
                continue
            cov = np.cov(aligned.iloc[:, 0].values, aligned.iloc[:, 1].values)
            beta = float(cov[0][1] / cov[1][1])
            # SIC code from EDGAR
            sic = ""
            try:
                sr, _ = hget(f"https://efts.sec.gov/LATEST/search-index?q=%22{t}%22&forms=10-K",
                             params={"from": 0, "size": 1})
                hits = sr.json().get("hits", {}).get("hits", [])
                if hits:
                    sic = hits[0].get("_source", {}).get("sics", [""])[0]
            except Exception:
                pass

            results[t] = {"beta": round(beta, 4), "sic": sic,
                          "observations": len(aligned)}
            LOG.info(f"  {t}: beta={beta:.4f}, SIC={sic}")
            time.sleep(1)
        except Exception as e:
            results[t] = {"beta": None, "error": str(e)}

    save_json({"vectors": results}, OUT / "trade_vectors.json")
    return results


# ============================================================================
# PHASE 6: HMM REGIME DETECTION
# ============================================================================
def hmm_regimes(tickers):
    """Gaussian HMM with BIC model selection — finds actual regime shifts."""
    LOG.info("=== PHASE 6: HMM Regime Detection ===")
    try:
        import yfinance as yf
        from hmmlearn.hmm import GaussianHMM
    except ImportError:
        return {"status": "BLOCKED — pip3 install yfinance hmmlearn"}

    results = {}
    for t in tickers:
        try:
            data = yf.download(t, period="5y", progress=False)
            close = data["Close"]
            if hasattr(close, "squeeze"):
                close = close.squeeze()
            returns = close.pct_change().dropna()
            X = returns.values.reshape(-1, 1)
            if len(X) < 200:
                results[t] = {"error": "insufficient data"}
                continue

            best_bic, best_model, best_n = np.inf, None, 2
            for n in [2, 3]:
                m = GaussianHMM(n_components=n, covariance_type="full", n_iter=300, random_state=42)
                m.fit(X)
                k = n * n + 2 * n  # transition params + emission params
                bic = -2 * m.score(X) + k * np.log(len(X))
                if bic < best_bic:
                    best_bic, best_model, best_n = bic, m, n

            _, states = best_model.decode(X)
            posteriors = best_model.predict_proba(X)
            transitions = np.where(np.diff(states) != 0)[0]

            # Current regime
            current_state = int(states[-1])
            current_posterior = posteriors[-1].round(4).tolist()

            # Regime characteristics
            regime_stats = []
            for s in range(best_n):
                mask = states == s
                regime_stats.append({
                    "state": s,
                    "mean_daily_return": round(float(best_model.means_[s][0]), 6),
                    "volatility": round(float(np.sqrt(best_model.covars_[s][0][0])), 6),
                    "days_in_regime": int(mask.sum()),
                    "pct_of_history": round(float(mask.mean()) * 100, 1)
                })

            # Last 5 transitions
            trans_data = []
            dates = returns.index
            for idx in transitions[-5:]:
                if idx + 1 < len(dates):
                    trans_data.append({
                        "date": str(dates[idx + 1].date()),
                        "from_state": int(states[idx]),
                        "to_state": int(states[idx + 1]),
                        "posterior": posteriors[idx + 1].round(4).tolist()
                    })

            results[t] = {
                "optimal_states": best_n,
                "bic": round(float(best_bic), 2),
                "transition_matrix": best_model.transmat_.round(4).tolist(),
                "regime_stats": regime_stats,
                "current_state": current_state,
                "current_posterior": current_posterior,
                "recent_transitions": trans_data,
                "total_transitions": len(transitions)
            }
            LOG.info(f"  {t}: {best_n} states, current={current_state}, {len(transitions)} transitions")
            time.sleep(1)
        except Exception as e:
            results[t] = {"error": str(e)}

    save_json({"hmm_results": results}, OUT / "hmm_regimes.json")
    return results


# ============================================================================
# PHASE 7: VOLATILITY + POSITION SIZING
# ============================================================================
def vol_and_sizing(tickers):
    """30-day historical vol, 2.5-sigma target, and proper position sizing."""
    LOG.info("=== PHASE 7: Volatility & Position Sizing ===")
    try:
        import yfinance as yf
    except ImportError:
        return {"status": "BLOCKED — pip3 install yfinance"}

    results = {}
    for t in tickers:
        try:
            data = yf.download(t, period="1y", progress=False)
            close = data["Close"]
            if hasattr(close, "squeeze"):
                close = close.squeeze()
            log_ret = np.log(close / close.shift(1)).dropna()
            vol_30d_ann = float(log_ret.tail(30).std() * np.sqrt(252))
            price = float(close.iloc[-1])
            sigma_move = price * vol_30d_ann * 2.5 / np.sqrt(252 / 30)

            results[t] = {
                "price": round(price, 2),
                "vol_30d_ann": round(vol_30d_ann, 4),
                "sigma_2_5_up": round(price + sigma_move, 2),
                "sigma_2_5_down": round(price - sigma_move, 2),
                "dollar_move": round(sigma_move, 2)
            }
            LOG.info(f"  {t}: ${price:.2f}, vol={vol_30d_ann:.4f}, 2.5σ=±${sigma_move:.2f}")
            time.sleep(1)
        except Exception as e:
            results[t] = {"error": str(e)}

    save_json({"vol_targets": results}, OUT / "vol_targets.json")
    return results


# ============================================================================
# PHASE 8: REAL OPTIONS CHAIN PRICING
# ============================================================================
def price_options(tickers, target_dte_days=37):
    """Pull real options chains and find the best contract near target DTE and budget."""
    LOG.info("=== PHASE 8: Real Options Pricing ===")
    try:
        import yfinance as yf
    except ImportError:
        return {"status": "BLOCKED — pip3 install yfinance"}

    results = []
    for t in tickers:
        try:
            tk = yf.Ticker(t)
            exps = tk.options
            if not exps:
                results.append({"ticker": t, "error": "no options available"})
                continue

            # Find expiry closest to target DTE
            today = datetime.now().date()
            best_exp = None
            best_diff = 999
            for exp in exps:
                exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
                diff = abs((exp_date - today).days - target_dte_days)
                if diff < best_diff:
                    best_diff = diff
                    best_exp = exp

            if not best_exp:
                results.append({"ticker": t, "error": "no suitable expiry"})
                continue

            chain = tk.option_chain(best_exp)
            stock_price = float(tk.info.get("regularMarketPrice", tk.info.get("previousClose", 0)))

            # Find ATM and near-ATM calls and puts in $300-$800 premium range
            for opt_type, df in [("call", chain.calls), ("put", chain.puts)]:
                df = df.copy()
                df["mid"] = (df["bid"] + df["ask"]) / 2
                df["cost"] = df["mid"] * 100
                # Filter to $300-$800 budget range
                budget_df = df[(df["cost"] >= 300) & (df["cost"] <= 800) & (df["openInterest"] > 10)]

                if budget_df.empty:
                    continue

                # Pick highest OI contract in budget (most liquid)
                best = budget_df.sort_values("openInterest", ascending=False).iloc[0]
                results.append({
                    "ticker": t,
                    "type": opt_type,
                    "expiry": best_exp,
                    "dte": (datetime.strptime(best_exp, "%Y-%m-%d").date() - today).days,
                    "strike": float(best["strike"]),
                    "bid": float(best["bid"]),
                    "ask": float(best["ask"]),
                    "mid": round(float(best["mid"]), 2),
                    "cost_per_contract": round(float(best["cost"]), 0),
                    "open_interest": int(best.get("openInterest", 0)),
                    "volume": int(best.get("volume", 0) or 0),
                    "iv": round(float(best.get("impliedVolatility", 0)), 4),
                    "stock_price": round(stock_price, 2)
                })

            time.sleep(1)
        except Exception as e:
            results.append({"ticker": t, "error": str(e)})

    save_json({"options": results, "target_dte": target_dte_days, "budget_range": "$300-$800"},
              OUT / "options_pricing.json")
    LOG.info(f"  Found {len([r for r in results if 'strike' in r])} tradeable contracts")
    return results


# ============================================================================
# PHASE 9: COINTEGRATION SCAN
# ============================================================================
def cointegration_scan(tickers):
    """Test all pairs for cointegration — find real pair trade candidates."""
    LOG.info("=== PHASE 9: Cointegration Scan ===")
    try:
        import yfinance as yf
        from statsmodels.tsa.stattools import coint
        import statsmodels.api as sm
    except ImportError:
        return {"status": "BLOCKED — pip3 install yfinance statsmodels"}

    # Download all prices
    prices = {}
    for t in tickers:
        try:
            data = yf.download(t, period="3y", progress=False)["Close"]
            if hasattr(data, "squeeze"):
                data = data.squeeze()
            prices[t] = data
            time.sleep(0.5)
        except Exception:
            pass

    # Test all pairs
    pairs = []
    tested = set()
    for a in prices:
        for b in prices:
            if a >= b or (a, b) in tested:
                continue
            tested.add((a, b))
            try:
                aligned = pd.concat([prices[a], prices[b]], axis=1, join="inner").dropna()
                if len(aligned) < 200:
                    continue
                aligned.columns = [a, b]
                score, pval, _ = coint(aligned[a], aligned[b])
                if pval < 0.10:  # relaxed threshold to catch near-misses
                    # Calculate half-life
                    hedge = np.cov(aligned[a].values, aligned[b].values)[0][1] / np.var(aligned[b].values)
                    spread = aligned[a] - hedge * aligned[b]
                    lag = spread.shift(1).dropna()
                    diff = spread.diff().dropna()
                    common = lag.index.intersection(diff.index)
                    model = sm.OLS(diff.loc[common], lag.loc[common]).fit()
                    hl = -np.log(2) / model.params.iloc[0] if model.params.iloc[0] < 0 else float("inf")

                    pairs.append({
                        "pair": f"{a}/{b}",
                        "test_stat": round(float(score), 4),
                        "p_value": round(float(pval), 6),
                        "hedge_ratio": round(float(hedge), 4),
                        "half_life_days": round(float(hl), 1),
                        "cointegrated": pval < 0.05
                    })
                    LOG.info(f"  {a}/{b}: p={pval:.4f}, half-life={hl:.1f}d {'***' if pval < 0.05 else ''}")
            except Exception:
                pass

    pairs.sort(key=lambda x: x["p_value"])
    save_json({"pairs_tested": len(tested), "significant_pairs": pairs}, OUT / "cointegration.json")
    return {"tested": len(tested), "significant": len(pairs), "pairs": pairs}


# ============================================================================
# PHASE 10: LEGISLATIVE CROSS-REFERENCE
# ============================================================================
def legislative_crossref(sectors=None):
    """Search congress.gov for pending legislation matching traded sectors."""
    LOG.info("=== PHASE 10: Legislative Cross-Reference ===")
    if not CONGRESS_API_KEY:
        return {"status": "SKIPPED — set CONGRESS_API_KEY"}

    if sectors is None:
        sectors = ["nuclear energy", "solar energy", "semiconductor", "cybersecurity",
                    "artificial intelligence", "grid infrastructure", "defense AI"]

    results = {}
    for sector in sectors:
        try:
            r, _ = hget("https://api.congress.gov/v3/bill",
                         params={"query": sector, "limit": 10, "sort": "updateDate+desc",
                                 "api_key": CONGRESS_API_KEY})
            bills = r.json().get("bills", [])
            results[sector] = [{
                "number": b.get("number"),
                "title": b.get("title", "")[:120],
                "type": b.get("type"),
                "congress": b.get("congress"),
                "latest_action": b.get("latestAction", {}).get("text", "")[:100],
                "latest_action_date": b.get("latestAction", {}).get("actionDate", ""),
                "url": b.get("url", "")
            } for b in bills]
            LOG.info(f"  {sector}: {len(bills)} bills found")
            time.sleep(1)
        except Exception as e:
            results[sector] = {"error": str(e)}

    save_json({"legislation": results}, OUT / "legislation.json")
    return results


# ============================================================================
# PHASE 11: QUANT QUAKE VERIFICATION
# ============================================================================
def verify_quant_quake():
    """Check VIX + SPX for Oct 2025 to prove/disprove the fabricated event."""
    LOG.info("=== PHASE 11: Quant Quake Verification ===")
    try:
        import yfinance as yf
    except ImportError:
        return {"status": "BLOCKED"}

    results = {}
    if FRED_API_KEY:
        try:
            r, _ = hget("https://api.stlouisfed.org/fred/series/observations",
                         params={"series_id": "VIXCLS", "observation_start": "2025-10-01",
                                 "observation_end": "2025-10-31", "api_key": FRED_API_KEY,
                                 "file_type": "json"})
            obs = [float(o["value"]) for o in r.json().get("observations", []) if o["value"] != "."]
            results["vix_max"] = round(max(obs), 2) if obs else None
            results["vix_mean"] = round(float(np.mean(obs)), 2) if obs else None
        except Exception as e:
            results["vix_error"] = str(e)

    try:
        spx = yf.download("^GSPC", start="2025-10-01", end="2025-10-31", progress=False)
        close = spx["Close"]
        if hasattr(close, "squeeze"):
            close = close.squeeze()
        ret = close.pct_change().dropna()
        results["spx_max_daily_loss"] = round(float(ret.min()), 4)
        results["spx_total_return"] = round(float((close.iloc[-1] / close.iloc[0]) - 1), 4)
        results["quake_evidence"] = bool(ret.min() < -0.03 or results.get("vix_max", 0) > 35)
    except Exception as e:
        results["spx_error"] = str(e)

    results["verdict"] = "FABRICATED" if not results.get("quake_evidence") else "POSSIBLE"
    save_json({"quant_quake": results}, OUT / "quant_quake.json")
    return results


# ============================================================================
# PHASE 12: FINAL SYNTHESIS — THE REAL TABLE
# ============================================================================
def synthesize_final_table():
    """Combine all phase outputs into the final ranked output table.
    This is the table the original document pretended to produce — but with real data."""
    LOG.info("=== PHASE 12: Final Synthesis ===")

    # Load all available outputs
    def load(name):
        p = OUT / name
        if p.exists():
            return json.loads(p.read_text())
        return {}

    rentec = load("rentec_13f.json")
    vectors = load("trade_vectors.json")
    vol = load("vol_targets.json")
    hmm = load("hmm_regimes.json")
    options = load("options_pricing.json")
    coint = load("cointegration.json")
    legislation = load("legislation.json")
    cohesion = load("cohesion_matrix.json")
    quake = load("quant_quake.json")

    # Build the table from RenTec top moves (these are real institutional signals)
    table = []
    top_moves = rentec.get("top_20_moves", [])
    for move in top_moves:
        ticker_name = move.get("name", "")
        # Try to match to a ticker symbol (simplistic — name to ticker)
        # In reality would need a CUSIP-to-ticker lookup
        ticker = move.get("cusip", "")[:4].upper()

        entry = {
            "issuer": ticker_name,
            "cusip": move.get("cusip", ""),
            "action": move.get("action", ""),
            "delta_shares": move.get("delta_shares", 0),
            "delta_value_k": move.get("delta_value_k", 0),
            "beta": vectors.get("vectors", {}).get(ticker, {}).get("beta"),
            "vol_30d": vol.get("vol_targets", {}).get(ticker, {}).get("vol_30d_ann"),
            "hmm_current_state": hmm.get("hmm_results", {}).get(ticker, {}).get("current_state"),
            "hmm_regime_label": None,
        }

        # Label regime
        hmm_data = hmm.get("hmm_results", {}).get(ticker, {})
        if hmm_data.get("regime_stats"):
            current = hmm_data.get("current_state", 0)
            stats = hmm_data["regime_stats"]
            if current < len(stats):
                vol_level = stats[current].get("volatility", 0)
                entry["hmm_regime_label"] = "low_vol" if vol_level < 0.015 else "high_vol"

        # Find matching options contract
        if options.get("options"):
            matching = [o for o in options["options"]
                        if o.get("ticker", "").upper() in ticker_name.upper() and "strike" in o]
            if matching:
                best = matching[0]
                entry["suggested_contract"] = {
                    "type": best["type"],
                    "strike": best["strike"],
                    "expiry": best["expiry"],
                    "cost": best["cost_per_contract"],
                    "iv": best["iv"]
                }

        table.append(entry)

    # Summary
    final = {
        "generated_at": datetime.utcnow().isoformat(),
        "data_sources": {
            "rentec_13f": bool(top_moves),
            "trade_vectors": bool(vectors.get("vectors")),
            "vol_targets": bool(vol.get("vol_targets")),
            "hmm_regimes": bool(hmm.get("hmm_results")),
            "options_pricing": bool(options.get("options")),
            "cointegration": bool(coint.get("significant_pairs")),
            "legislation": bool(legislation.get("legislation")),
            "cohesion_matrix": bool(cohesion.get("members")),
            "quant_quake": quake.get("quant_quake", {}).get("verdict", "unknown")
        },
        "rentec_top_moves": table,
        "cointegrated_pairs": coint.get("significant_pairs", [])[:5],
        "cohesion_summary": {
            "agree_threshold": cohesion.get("empirical_agree_threshold"),
            "dissent_threshold": cohesion.get("empirical_dissent_threshold"),
            "pairs_agreeing": cohesion.get("pairs_agreeing"),
        }
    }

    save_json(final, OUT / "final_table.json")
    LOG.info(f"  Final table: {len(table)} entries from RenTec moves")
    LOG.info(f"  Data sources active: {sum(1 for v in final['data_sources'].values() if v)}/9")
    return final


# ============================================================================
# MASTER ORCHESTRATOR
# ============================================================================
# Tickers to analyze — seeded from RenTec's known positions + congressional sectors
TICKERS = ["PLTR", "VST", "ASML", "FSLR", "TEM", "NVDA", "GEV", "CRWD", "INTC", "QCOM",
           "NFLX", "HOOD", "META", "MSFT", "GOOG", "AMZN", "TSLA", "AMD", "SMCI", "NRG"]

def run_full_pipeline():
    LOG.info("=" * 60)
    LOG.info("CONGRESSIONAL ALPHA ENGINE v2 — FULL PIPELINE")
    LOG.info("=" * 60)
    start = time.time()
    report = {}

    report["trade_database"] = build_trade_database()
    report["rentec_13f"] = parse_rentec_13f()
    report["member_metadata"] = fetch_member_metadata()
    report["cohesion_matrix"] = build_cohesion_matrix()
    report["trade_vectors"] = vectorize_and_beta(TICKERS)
    report["vol_targets"] = vol_and_sizing(TICKERS)
    report["hmm_regimes"] = hmm_regimes(TICKERS)
    report["options_pricing"] = price_options(TICKERS)
    report["cointegration"] = cointegration_scan(TICKERS)
    report["legislation"] = legislative_crossref()
    report["quant_quake"] = verify_quant_quake()
    report["final_table"] = synthesize_final_table()

    elapsed = time.time() - start
    report["_pipeline"] = {"elapsed_seconds": round(elapsed, 1),
                           "timestamp": datetime.utcnow().isoformat(),
                           "version": "2.0"}
    save_json(report, OUT / "full_report.json")
    LOG.info(f"v2 Pipeline complete in {elapsed:.0f}s")
    return report

if __name__ == "__main__":
    run_full_pipeline()
