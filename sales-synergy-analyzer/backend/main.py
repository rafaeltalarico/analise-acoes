import asyncio
import email as email_lib
import hmac
import imaplib
import os
import re
import sqlite3
import time
import httpx
import holidays
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone, time as dt_time
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

load_dotenv()

import yfinance as yf
import pandas as pd

# Cache de resultados de earnings por ticker (TTL de 24h)
_earnings_cache: dict = {}
_EARNINGS_CACHE_TTL = 86400  # segundos

AV_BASE = "https://www.alphavantage.co/query"

from services.snowflake_service import get_snowflake_analysis, get_peers, get_fallback_peers
from services.claude_service import translate_news_items
from whatsapp_handler import (
    wa_db_init,
    process_wa_message,
    parse_uazapi_message,
    wa_configure_webhook,
    wa_post_movers,
    wa_post_news,
)

STEP_TIMEOUT = 30

SECTOR_NAMES = [
    "Technology", "Healthcare", "Financial Services",
    "Consumer Cyclical", "Communication Services",
    "Energy", "Industrials", "Consumer Defensive",
    "Utilities", "Real Estate", "Basic Materials",
]

SECTOR_NORMALIZE = {
    "technology": "Technology",
    "tech": "Technology",
    "information technology": "Technology",
    "healthcare": "Healthcare",
    "health care": "Healthcare",
    "financial": "Financial Services",
    "financials": "Financial Services",
    "financial services": "Financial Services",
    "consumer cyclical": "Consumer Cyclical",
    "consumer discretionary": "Consumer Cyclical",
    "communication": "Communication Services",
    "communication services": "Communication Services",
    "energy": "Energy",
    "industrials": "Industrials",
    "industrial": "Industrials",
    "consumer defensive": "Consumer Defensive",
    "consumer staples": "Consumer Defensive",
    "utilities": "Utilities",
    "real estate": "Real Estate",
    "basic materials": "Basic Materials",
    "materials": "Basic Materials",
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _f(v) -> Optional[float]:
    try:
        return round(float(v), 2) if v is not None else None
    except Exception:
        return None


def _fmt_large(v) -> Optional[str]:
    try:
        n = float(v)
        if n >= 1_000_000_000_000: return f"{n/1e12:.2f}T"
        if n >= 1_000_000_000:     return f"{n/1e9:.2f}B"
        if n >= 1_000_000:         return f"{n/1e6:.2f}M"
        return f"{n:,.0f}"
    except Exception:
        return None


def _fetch_price_data(info: dict) -> dict:
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    change_amount = _f(info.get("regularMarketChange"))
    prev_close_val = _f(info.get("previousClose"))
    change_pct_val = (
        round(change_amount / prev_close_val * 100, 2)
        if change_amount is not None and prev_close_val
        else None
    )
    return {
        "current":     _f(price),
        "change":      change_amount,
        "change_pct":  change_pct_val,
        "prev_close":  _f(info.get("open")),
        "day_high":    _f(info.get("dayHigh")),
        "day_low":     _f(info.get("dayLow")),
        "week52_high": _f(info.get("fiftyTwoWeekHigh")),
        "week52_low":  _f(info.get("fiftyTwoWeekLow")),
        "market_cap":  _fmt_large(info.get("marketCap")),
        "avg_volume":  _fmt_large(info.get("averageVolume")),
        "beta":        _f(info.get("beta")),
        "currency":    info.get("currency", "USD"),
    }


def _fetch_analysts(price: Optional[float], info: dict, stock=None) -> dict:
    result = {
        "price_target": {
            "current": price,
            "mean":    _f(info.get("targetMeanPrice")),
        },
        "recommendation":     info.get("recommendationKey", "N/A"),
        "number_of_analysts": info.get("numberOfAnalystOpinions"),
        "rec_breakdown":      None,
    }

    if stock is not None:
        try:
            rec_sum = stock.recommendations_summary
            if rec_sum is not None and not rec_sum.empty:
                row = rec_sum.iloc[0]
                strong_buy  = int(row.get("strongBuy",  0) or 0)
                buy         = int(row.get("buy",        0) or 0)
                hold        = int(row.get("hold",       0) or 0)
                sell        = int(row.get("sell",       0) or 0)
                strong_sell = int(row.get("strongSell", 0) or 0)
                total = strong_buy + buy + hold + sell + strong_sell
                if total > 0:
                    rec_key = result["recommendation"]
                    if rec_key in ("strong_buy", "buy"):
                        count = strong_buy + buy
                    elif rec_key == "hold":
                        count = hold
                    elif rec_key in ("sell", "strong_sell"):
                        count = sell + strong_sell
                    else:
                        count = strong_buy + buy
                    result["rec_breakdown"] = {
                        "count": count,
                        "total": total,
                    }
        except Exception:
            pass

    return result


def _get_close_df(data: pd.DataFrame) -> pd.DataFrame:
    if data.empty:
        return pd.DataFrame()
    if isinstance(data.columns, pd.MultiIndex):
        lvl0 = data.columns.get_level_values(0)
        lvl1 = data.columns.get_level_values(1)
        if "Close" in lvl0:
            return data["Close"]
        if "Close" in lvl1:
            return data.xs("Close", level=1, axis=1)
    if "Close" in data.columns:
        return data[["Close"]]
    return pd.DataFrame()


# ---------------------------------------------------------------------------
# Telegram text formatter
# ---------------------------------------------------------------------------

def _score_bar(score: int, max_score: int, width: int = 10) -> str:
    filled = round(score / max_score * width) if max_score > 0 else 0
    return "█" * filled + "░" * (width - filled)


def _to_float_safe(value) -> Optional[float]:
    if value in (None, "None", ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _av_get(function: str, symbol: str, api_key: str) -> dict:
    params: dict = {"function": function, "apikey": api_key}
    if symbol:
        params["symbol"] = symbol
    with httpx.Client(timeout=30) as client:
        resp = client.get(AV_BASE, params=params)
    resp.raise_for_status()
    data = resp.json()
    if "Error Message" in data:
        raise RuntimeError(data["Error Message"])
    if "Note" in data or "Information" in data:
        raise RuntimeError(f"Rate limit AV: {data.get('Note') or data.get('Information')}")
    return data


def _fetch_earnings_history(stock: yf.Ticker) -> list:
    ticker = stock.ticker.upper()
    api_key = os.getenv("ALPHA_VANTAGE_API_KEY")

    cached = _earnings_cache.get(ticker)
    if cached and (time.time() - cached[0]) < _EARNINGS_CACHE_TTL:
        return cached[1]

    result = _fetch_via_alpha_vantage(stock, ticker, api_key) if api_key else []
    if not result:
        result = _fetch_via_yfinance(stock)

    _earnings_cache[ticker] = (time.time(), result)
    return result


def _fetch_via_alpha_vantage(stock: yf.Ticker, ticker: str, api_key: str) -> list:
    try:
        av_earnings = _av_get("EARNINGS", ticker, api_key)
        time.sleep(1.1)
        av_estimates = _av_get("EARNINGS_ESTIMATES", ticker, api_key)

        rev_actuals: dict = {}
        try:
            qi = stock.quarterly_income_stmt
            for row_name in ["Total Revenue", "TotalRevenue", "Revenue"]:
                if row_name in qi.index:
                    for col in qi.columns:
                        val = qi.loc[row_name, col]
                        if pd.notna(val):
                            rev_actuals[pd.Timestamp(col).strftime("%Y-%m-%d")] = float(val)
                    break
        except Exception:
            pass

        rev_estimates: dict = {}
        for est in av_estimates.get("estimates", []):
            if est.get("horizon") != "fiscal quarter":
                continue
            val = _to_float_safe(est.get("revenue_estimate_average"))
            if val is not None:
                rev_estimates[est["date"]] = val

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        results = []
        for entry in av_earnings.get("quarterlyEarnings", []):
            reported_date = entry.get("reportedDate", "")
            if not reported_date or reported_date > today:
                continue

            lpa_act = _to_float_safe(entry.get("reportedEPS"))
            if lpa_act is None:
                continue

            lpa_est  = _to_float_safe(entry.get("estimatedEPS"))
            lpa_surp = _to_float_safe(entry.get("surprisePercentage"))
            lpa_beat = (lpa_act > lpa_est if lpa_act != lpa_est else None) if lpa_est is not None else None

            fiscal_date = entry.get("fiscalDateEnding", "")
            rev_act = rev_actuals.get(fiscal_date)
            rev_est = rev_estimates.get(fiscal_date)
            rev_surp = None
            rev_beat = None
            if rev_act is not None and rev_est:
                rev_surp = round((rev_act - rev_est) / abs(rev_est) * 100, 2)
                rev_beat = rev_act > rev_est if rev_act != rev_est else None

            try:
                date_label = pd.Timestamp(fiscal_date).strftime("%b %Y")
            except Exception:
                date_label = fiscal_date

            results.append({
                "date": date_label,
                "lpa_estimate": round(lpa_est, 2) if lpa_est is not None else None,
                "lpa_actual": round(lpa_act, 2),
                "lpa_surprise_pct": round(lpa_surp, 2) if lpa_surp is not None else None,
                "lpa_beat": lpa_beat,
                "rev_estimate": rev_est,
                "rev_actual": rev_act,
                "rev_surprise_pct": rev_surp,
                "rev_beat": rev_beat,
            })

            if len(results) == 4:
                break

        return results

    except Exception as e:
        print(f"Erro Alpha Vantage earnings ({ticker}): {e}")
        return []


def _fetch_via_yfinance(stock: yf.Ticker) -> list:
    try:
        df = stock.earnings_dates
        if df is None or df.empty or "Reported EPS" not in df.columns:
            return []

        past = df[df["Reported EPS"].notna()].sort_index(ascending=False).head(4)
        if past.empty:
            return []

        has_rev = "Reported Revenue" in df.columns and "Revenue Estimate" in df.columns
        results = []
        for dt, row in past.iterrows():
            date_label = pd.Timestamp(dt).strftime("%b %Y")

            lpa_est  = row.get("EPS Estimate")
            lpa_act  = row.get("Reported EPS")
            lpa_surp = row.get("Surprise(%)")

            lpa_est_f  = None if (lpa_est is None or pd.isna(lpa_est))  else round(float(lpa_est), 2)
            lpa_act_f  = None if (lpa_act is None or pd.isna(lpa_act))  else round(float(lpa_act), 2)
            lpa_surp_f = None if (lpa_surp is None or pd.isna(lpa_surp)) else round(float(lpa_surp), 2)
            lpa_beat   = (lpa_act_f > lpa_est_f if lpa_act_f != lpa_est_f else None) if lpa_act_f is not None and lpa_est_f is not None else None

            entry = {
                "date": date_label,
                "lpa_estimate": lpa_est_f, "lpa_actual": lpa_act_f,
                "lpa_surprise_pct": lpa_surp_f, "lpa_beat": lpa_beat,
                "rev_estimate": None, "rev_actual": None,
                "rev_surprise_pct": None, "rev_beat": None,
            }

            if has_rev:
                rev_est  = row.get("Revenue Estimate")
                rev_act  = row.get("Reported Revenue")
                rev_surp = row.get("Revenue Surprise(%)")
                rev_est_f  = None if (rev_est is None or pd.isna(rev_est))  else float(rev_est)
                rev_act_f  = None if (rev_act is None or pd.isna(rev_act))  else float(rev_act)
                rev_surp_f = None if (rev_surp is None or pd.isna(rev_surp)) else round(float(rev_surp), 2)
                rev_beat   = (rev_act_f > rev_est_f if rev_act_f != rev_est_f else None) if rev_act_f is not None and rev_est_f is not None else None
                entry.update({"rev_estimate": rev_est_f, "rev_actual": rev_act_f, "rev_surprise_pct": rev_surp_f, "rev_beat": rev_beat})

            results.append(entry)

        return results

    except Exception as e:
        print(f"Erro yfinance earnings history: {e}")
        return []


def _fmt_rev(value) -> str:
    if value is None:
        return "—"
    abs_v = abs(value)
    if abs_v >= 1e12:
        return f"${value/1e12:.1f}T"
    if abs_v >= 1e9:
        return f"${value/1e9:.1f}B"
    if abs_v >= 1e6:
        return f"${value/1e6:.1f}M"
    return f"${value:.0f}"


def _format_earnings_section(earnings: list) -> str:
    if not earnings:
        return ""

    has_rev = any(e.get("rev_actual") is not None for e in earnings)
    parts = ["", "<b>📊 RESULTADOS TRIMESTRAIS</b>"]

    for e in earnings:
        lpa_act = e.get("lpa_actual")
        if lpa_act is None:
            continue

        date     = e.get("date", "")
        lpa_est  = e.get("lpa_estimate")
        lpa_surp = e.get("lpa_surprise_pct")
        lpa_beat = e.get("lpa_beat")
        lpa_icon = "✅" if lpa_beat is True else ("❌" if lpa_beat is False else "➖")

        lpa_proj_s = f"  proj ${lpa_est:.2f}" if lpa_est is not None else ""
        lpa_surp_s = ""
        if lpa_surp is not None:
            sign = "+" if lpa_surp >= 0 else ""
            lpa_surp_s = f"  {sign}{lpa_surp:.1f}%"

        block = f"LPA {lpa_icon}  ${lpa_act:.2f}{lpa_proj_s}{lpa_surp_s}"

        if has_rev:
            rev_act  = e.get("rev_actual")
            rev_est  = e.get("rev_estimate")
            rev_surp = e.get("rev_surprise_pct")
            rev_beat = e.get("rev_beat")
            rev_icon = "✅" if rev_beat is True else ("❌" if rev_beat is False else "➖")

            rev_proj_s = f"  proj {_fmt_rev(rev_est)}" if rev_est is not None else ""
            rev_surp_s = ""
            if rev_surp is not None:
                sign = "+" if rev_surp >= 0 else ""
                rev_surp_s = f"  {sign}{rev_surp:.1f}%"

            if rev_act is not None:
                block += f"\nRec {rev_icon}  {_fmt_rev(rev_act)}{rev_proj_s}{rev_surp_s}"

        parts.append("")
        parts.append(f"<b>{date}</b>")
        parts.append(f"<code>{block}</code>")

    return "\n".join(parts)


def format_telegram_analysis(
    ticker: str,
    company_name: str,
    sector: str,
    price_data: dict,
    snowflake: dict,
    analysts: dict,
    earnings: list = None,
) -> str:
    price = price_data.get("current")
    change = price_data.get("change")
    change_pct = price_data.get("change_pct")
    market_cap = price_data.get("market_cap")

    change_icon = "📈" if (change or 0) >= 0 else "📉"
    change_str = ""
    if change is not None and change_pct is not None:
        sign = "+" if change >= 0 else ""
        change_str = f"  {change_icon} {sign}{change:.2f} ({sign}{change_pct:.2f}%)"

    lines = [
        f"<b>📊 {ticker} — {company_name}</b>",
        f"💵 <b>${price:.2f}</b>{change_str}" if price else "💵 Preço indisponível",
    ]
    if sector and sector not in ("N/A", ""):
        cap_str = f" | Mkt Cap: {market_cap}" if market_cap else ""
        lines.append(f"Setor: {sector}{cap_str}")

    # Snowflake section
    if snowflake:
        lines += ["", "<b>❄️ ANÁLISE SNOWFLAKE</b>"]
        section_labels = {
            "value":    "Valuation",
            "future":   "Crescimento",
            "past":     "Desempenho",
            "health":   "Saúde Fin.",
            "dividend": "Dividendos",
        }
        total_score = total_max = 0
        for key, label in section_labels.items():
            group = snowflake.get(key)
            if not group:
                continue
            score = group.get("score", 0)
            max_s = group.get("max", 6)
            total_score += score
            total_max += max_s
            bar = _score_bar(score, max_s)
            icon = "✅" if score >= max_s * 0.6 else ("⚠️" if score >= max_s * 0.3 else "❌")
            lines.append(f"<code>{label:<13} {icon} {score}/{max_s}  {bar}</code>")
        if total_max > 0:
            pct = round(total_score / total_max * 100)
            lines.append(f"\n<b>Total: {total_score}/{total_max} ({pct}%)</b>")

    # Price Target section
    pt = analysts.get("price_target", {})
    mean = pt.get("mean")
    recommendation = analysts.get("recommendation", "")
    n_analysts = analysts.get("number_of_analysts")
    rec_breakdown = analysts.get("rec_breakdown")

    if mean:
        lines += ["", "<b>🎯 PRICE TARGET (Consenso)</b>"]
        upside_str = ""
        if price:
            upside_pct = (mean - price) / price * 100
            sign = "+" if upside_pct >= 0 else ""
            upside_str = f"  ({sign}{upside_pct:.1f}% upside)"
        lines.append(f"Médio:  ${mean:.2f}{upside_str}")
        if recommendation and recommendation not in ("N/A", "none", ""):
            rec_map = {
                "strong_buy":  "Strong Buy 🟢",
                "buy":         "Buy 🟢",
                "hold":        "Hold 🟡",
                "sell":        "Sell 🔴",
                "strong_sell": "Strong Sell 🔴",
            }
            rec_label = rec_map.get(recommendation, recommendation.replace("_", " ").title())
            if rec_breakdown:
                n_str = f" ({rec_breakdown['count']}/{rec_breakdown['total']} analistas)"
            elif n_analysts:
                n_str = f" ({n_analysts} analistas)"
            else:
                n_str = ""
            lines.append(f"📌 Recomendação: {rec_label}{n_str}")

    # Earnings history section
    if earnings:
        section = _format_earnings_section(earnings)
        if section:
            lines.append(section)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Market data helpers
# ---------------------------------------------------------------------------

def _yf_screen_movers(mover_type: str, limit: int) -> list:
    from yfinance.screener.screener import screen
    screener_id = "day_gainers" if mover_type == "gainers" else "day_losers"
    data   = screen(screener_id, count=max(limit * 4, 25))
    quotes = data.get("quotes", [])

    results = []
    for q in quotes:
        symbol = q.get("symbol", "")
        price  = _to_float_safe(q.get("regularMarketPrice"))

        if symbol.endswith(("W", "U")) or "." in symbol:
            continue
        if price is None or price < 5.0:
            continue

        change     = _to_float_safe(q.get("regularMarketChange"))
        change_pct = _to_float_safe(q.get("regularMarketChangePercent"))
        results.append({
            "ticker":     symbol,
            "price":      round(price, 2),
            "change":     round(change, 2) if change is not None else None,
            "change_pct": round(change_pct, 2) if change_pct is not None else None,
        })

        if len(results) == limit:
            break

    return results


# ---------------------------------------------------------------------------
# Gmail / GuruFocus helpers
# ---------------------------------------------------------------------------

def _fix_encoding(text: str) -> str:
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _html_to_text(html: str) -> str:
    from html.parser import HTMLParser

    class _Extractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts: list[str] = []
            self._skip = False

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self._skip = True
            if tag in ("p", "br", "li", "div", "tr"):
                self.parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self._skip = False

        def handle_data(self, data):
            if not self._skip:
                self.parts.append(data)

    extractor = _Extractor()
    extractor.feed(html)
    return "".join(extractor.parts)


def _fetch_gurufocus_body() -> tuple[str, str]:
    gmail_user = os.getenv("GMAIL_USER", "")
    gmail_pass = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not gmail_user or not gmail_pass:
        raise RuntimeError("GMAIL_USER ou GMAIL_APP_PASSWORD não configurados.")

    with imaplib.IMAP4_SSL("imap.gmail.com") as mail:
        mail.login(gmail_user, gmail_pass)
        mail.select("inbox")

        _, d1 = mail.search(None, 'FROM "gurufocus@gurufocus.com" SUBJECT "First Look"')
        _, d2 = mail.search(None, 'FROM "gurufocus@gurufocus.com" SUBJECT "Market Today"')
        ids1 = d1[0].split() if d1[0] else []
        ids2 = d2[0].split() if d2[0] else []
        ids = sorted(ids1 + ids2, key=int)

        if not ids:
            raise RuntimeError("Nenhum email 'First Look' ou 'Market Today' do GuruFocus encontrado.")

        _, msg_data = mail.fetch(ids[-1], "(RFC822)")
        msg = email_lib.message_from_bytes(msg_data[0][1])

        subject_parts = email_lib.header.decode_header(msg["Subject"])[0]
        subject_str = (
            subject_parts[0].decode(subject_parts[1] or "utf-8")
            if isinstance(subject_parts[0], bytes)
            else subject_parts[0]
        )
        subject_str = _fix_encoding(subject_str)

        plain = html = ""
        if msg.is_multipart():
            for part in msg.walk():
                ct = part.get_content_type()
                charset = part.get_content_charset() or "utf-8"
                if ct == "text/plain" and not plain:
                    plain = part.get_payload(decode=True).decode(charset, errors="replace")
                elif ct == "text/html" and not html:
                    html = part.get_payload(decode=True).decode(charset, errors="replace")
        else:
            charset = msg.get_content_charset() or "utf-8"
            raw = msg.get_payload(decode=True).decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html = raw
            else:
                plain = raw

        body = plain if plain.strip() else _html_to_text(html)
        return subject_str, body


def _parse_stock_news(body: str) -> list[str]:
    m = re.search(r"Stock News\s*\n", body)
    if not m:
        return []

    after = body[m.end():]
    items = []

    if re.search(r"^\*\s+\w", after, re.MULTILINE):
        for line in after.splitlines():
            line = line.strip()
            if not line:
                continue
            if not line.startswith("*") and re.match(r"^[A-Z][A-Za-z\s]{2,35}$", line):
                break
            if not line.startswith("*"):
                continue
            line = line[1:].strip()
            line = re.sub(r"\s*Source:\s*\[[^\]]+\]\([^)]+\)\.?\s*$", "", line)
            line = re.sub(r"\[([A-Z]{1,5})\]\([^)]+\)", r"\1", line)
            line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
            line = _fix_encoding(line).strip().rstrip(".")
            if line:
                items.append(line)
        return items

    for line in after.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) < 45 and ": " not in line and re.match(r"^[A-Z][A-Za-z\s]+$", line):
            break
        if ": " not in line:
            continue
        line = re.sub(r"\s*Source:\s*[^.]+\.\s*$", "", line)
        line = _fix_encoding(line).strip().rstrip(".")
        if len(line) > 20:
            items.append(line)

    return items


# ---------------------------------------------------------------------------
# Telegram bot handlers
# ---------------------------------------------------------------------------

_tg_app: Optional[Application] = None
_MAIN_MENU_TEXT = "🤖 <b>Bem-vindo ao Radar de Ativos</b>\n\nEscolha uma opção:"
_MAX_MSG = 4096

_LOG_DIR    = "/app/logs"
_LOG_FILE   = "/app/logs/interactions.log"
_USERS_FILE = "/app/logs/users.txt"
_DB_FILE    = "/app/logs/users.db"

_TRIAL_DAYS   = 7
_PIX_KEY      = os.getenv("PIX_KEY", "61694478000115")
_MONTHLY_PRICE = os.getenv("MONTHLY_PRICE", "9,90")


def _log(chat_id: int, action: str, user=None):
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        known = set()
        if os.path.exists(_USERS_FILE):
            with open(_USERS_FILE) as f:
                known = {l.strip() for l in f if l.strip()}
        is_new = str(chat_id) not in known
        if is_new:
            with open(_USERS_FILE, "a") as f:
                f.write(f"{chat_id}\n")
        tag = "NOVO" if is_new else "----"
        first_name = (getattr(user, "first_name", "") or "").strip()
        username = (getattr(user, "username", "") or "").strip()
        name_str = first_name
        if username:
            name_str += f" (@{username})"
        with open(_LOG_FILE, "a") as f:
            f.write(f"{now} | {tag} | {chat_id} | {name_str} | {action}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# SQLite — subscription control
# ---------------------------------------------------------------------------

def _db_init():
    os.makedirs(_LOG_DIR, exist_ok=True)
    con = sqlite3.connect(_DB_FILE)
    con.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            chat_id             INTEGER PRIMARY KEY,
            first_name          TEXT    DEFAULT '',
            username            TEXT    DEFAULT '',
            first_seen          TEXT    NOT NULL,
            trial_expires       TEXT    NOT NULL,
            subscription_expires TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS pagamentos (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id         INTEGER NOT NULL,
            valor           REAL    NOT NULL,
            data_pagamento  TEXT    NOT NULL,
            dias            INTEGER NOT NULL,
            observacao      TEXT    DEFAULT ''
        )
    """)
    con.commit()
    con.close()


def _db_get_user(chat_id: int) -> Optional[dict]:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM subscriptions WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        con.close()
        return dict(row) if row else None
    except Exception:
        return None


def _db_register_user(chat_id: int, first_name: str, username: str):
    now = datetime.now(timezone.utc)
    trial_expires = now + timedelta(days=_TRIAL_DAYS)
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute("""
            INSERT OR IGNORE INTO subscriptions
                (chat_id, first_name, username, first_seen, trial_expires)
            VALUES (?, ?, ?, ?, ?)
        """, (chat_id, first_name, username, now.isoformat(), trial_expires.isoformat()))
        con.execute("""
            UPDATE subscriptions SET first_name=?, username=?
            WHERE chat_id=?
        """, (first_name, username, chat_id))
        con.commit()
        con.close()
    except Exception:
        pass


def _db_set_subscription(chat_id: int, expires: datetime):
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute(
            "UPDATE subscriptions SET subscription_expires=? WHERE chat_id=?",
            (expires.isoformat(), chat_id)
        )
        con.commit()
        con.close()
    except Exception:
        pass


def _db_list_users() -> list[dict]:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM subscriptions ORDER BY first_seen"
        ).fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _db_record_payment(chat_id: int, valor: float, dias: int, observacao: str = ""):
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute(
            "INSERT INTO pagamentos (chat_id, valor, data_pagamento, dias, observacao) VALUES (?, ?, ?, ?, ?)",
            (chat_id, valor, datetime.now(timezone.utc).isoformat(), dias, observacao)
        )
        con.commit()
        con.close()
    except Exception:
        pass


def _db_get_payments(chat_id: int) -> list[dict]:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM pagamentos WHERE chat_id=? ORDER BY data_pagamento", (chat_id,)
        ).fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _check_access(chat_id: int, tg_user=None) -> tuple[bool, str]:
    """Returns (allowed, status). Status: 'trial:N', 'active', 'expired'.
    Auto-registers the user if not in the DB yet (trial starts on first interaction)."""
    user = _db_get_user(chat_id)
    if not user:
        first_name = (getattr(tg_user, "first_name", "") or "").strip()
        username = (getattr(tg_user, "username", "") or "").strip()
        _db_register_user(chat_id, first_name, username)
        return True, "trial:7"
    now = datetime.now(timezone.utc)
    trial_exp = datetime.fromisoformat(user["trial_expires"])
    if now <= trial_exp:
        days_left = max(1, (trial_exp - now).days + 1)
        return True, f"trial:{days_left}"
    sub_exp_str = user.get("subscription_expires")
    if sub_exp_str:
        sub_exp = datetime.fromisoformat(sub_exp_str)
        if now <= sub_exp:
            return True, "active"
    return False, "expired"


async def _send_access_denied(update: Update):
    text = (
        "🔒 <b>Seu período de teste de 7 dias encerrou.</b>\n\n"
        "Para continuar usando o bot, assine o plano mensal:\n\n"
        f"💰 <b>R$ {_MONTHLY_PRICE}/mês</b> via Pix\n"
        f"Chave: <code>{_PIX_KEY}</code>\n\n"
        "Após o pagamento, envie o comprovante diretamente neste chat "
        "e libero seu acesso em até 2 horas."
    )
    if update.callback_query:
        await update.callback_query.answer("Acesso expirado")
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def _send_welcome(update: Update):
    text = (
        "👋 <b>Bem-vindo ao Radar de Ativos!</b>\n\n"
        "Seu período de teste gratuito de <b>7 dias</b> começou agora.\n\n"
        "🤖 <b>Bem-vindo ao Radar de Ativos</b>\n\nEscolha uma opção:"
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            text, reply_markup=_main_menu_markup(), parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(
            text, reply_markup=_main_menu_markup(), parse_mode=ParseMode.HTML
        )


def _stats_text() -> str:
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        users = 0
        if os.path.exists(_USERS_FILE):
            with open(_USERS_FILE) as f:
                users = sum(1 for l in f if l.strip())
        interactions = 0
        recent = []
        if os.path.exists(_LOG_FILE):
            with open(_LOG_FILE) as f:
                lines = [l.strip() for l in f if l.strip()]
            interactions = len(lines)
            recent = lines[-10:]
        lines_out = [
            "📊 <b>Estatísticas do Bot</b>",
            "",
            f"👥 Usuários únicos: <b>{users}</b>",
            f"🔢 Total de interações: <b>{interactions}</b>",
            "",
            "<b>Últimas 10 interações:</b>",
        ] + [f"<code>{l}</code>" for l in recent]
        return "\n".join(lines_out)
    except Exception as e:
        return f"Erro ao ler estatísticas: {e}"


def _main_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📈 Analisar Ação", callback_data="ask_ticker")],
        [
            InlineKeyboardButton("🔥 Maiores Altas", callback_data="get_gainers"),
            InlineKeyboardButton("📉 Maiores Baixas", callback_data="get_losers"),
        ],
        [InlineKeyboardButton("🏢 Buscar por Setor", callback_data="get_sectors")],
        [InlineKeyboardButton("📰 Resumo do Dia", callback_data="get_summary")],
    ])


def _back_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 Menu Principal", callback_data="send_menu")],
    ])


def _analysis_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Nova Análise", callback_data="ask_ticker")],
        [InlineKeyboardButton("🔙 Menu Principal", callback_data="send_menu")],
    ])


def _truncate(text: str, max_len: int = _MAX_MSG) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len - 40] + "\n\n<i>[Mensagem truncada]</i>"


async def _show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_ticker"] = False
    markup = _main_menu_markup()
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            _MAIN_MENU_TEXT, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(
            _MAIN_MENU_TEXT, reply_markup=markup, parse_mode=ParseMode.HTML
        )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    _db_register_user(
        update.effective_chat.id,
        (getattr(u, "first_name", "") or "").strip(),
        (getattr(u, "username", "") or "").strip(),
    )
    _log(update.effective_chat.id, "/start", u)
    await _show_main_menu(update, context)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = os.getenv("OWNER_CHAT_ID", "")
    if owner_id and str(update.effective_chat.id) != owner_id:
        return
    await update.message.reply_text(_stats_text(), parse_mode=ParseMode.HTML)


async def cb_send_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    _log(update.effective_chat.id, "menu_principal", update.effective_user)
    await _show_main_menu(update, context)


async def cb_ask_ticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    # Delete previous orphaned "Digite o ticker..." prompt if it exists
    prev_msg_id = context.user_data.get("ask_ticker_msg_id")
    if prev_msg_id and prev_msg_id != update.callback_query.message.message_id:
        try:
            await context.bot.delete_message(
                chat_id=update.effective_chat.id,
                message_id=prev_msg_id,
            )
        except Exception:
            pass
    context.user_data["awaiting_ticker"] = True
    await update.callback_query.edit_message_text(
        "Digite o ticker da ação que deseja analisar:\n<i>Exemplos: AAPL, MSFT, NVDA, KLAC</i>",
        reply_markup=_back_markup(),
        parse_mode=ParseMode.HTML,
    )
    context.user_data["ask_ticker_msg_id"] = update.callback_query.message.message_id


async def _build_movers_keyboard(mover_type: str):
    """Returns (header_text, InlineKeyboardMarkup) with one button per stock."""
    results = await asyncio.to_thread(_yf_screen_movers, mover_type, 7)
    if not results:
        return "📊 Sem dados disponíveis no momento.", InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 Menu Principal", callback_data="send_menu")]
        ])
    header = (
        "🔥 <b>MAIORES ALTAS DO DIA</b>\n\n<i>Clique em um ativo para analisar:</i>"
        if mover_type == "gainers"
        else "📉 <b>MAIORES BAIXAS DO DIA</b>\n\n<i>Clique em um ativo para analisar:</i>"
    )
    keyboard = []
    for r in results:
        pct = r.get("change_pct") or 0
        sign = "+" if pct >= 0 else ""
        label = f"{r['ticker']}  ${r['price']:.2f}  {sign}{pct:.2f}%"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"analyze:{r['ticker']}")])
    keyboard.append([InlineKeyboardButton("🔙 Menu Principal", callback_data="send_menu")])
    return header, InlineKeyboardMarkup(keyboard)


async def _build_movers_text(mover_type: str) -> str:
    results = await asyncio.to_thread(_yf_screen_movers, mover_type, 5)
    if not results:
        return "📊 Sem dados disponíveis no momento."
    header = "🔥 <b>MAIORES ALTAS DO DIA</b>" if mover_type == "gainers" else "📉 <b>MAIORES BAIXAS DO DIA</b>"
    lines = [header, ""]
    for r in results:
        pct = r.get("change_pct") or 0
        sign = "+" if pct >= 0 else ""
        lines.append(f"<b>{r['ticker']}</b>  ${r['price']:.2f}  {sign}{pct:.2f}%")
    return "\n".join(lines)


async def cb_get_sectors(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    _log(update.effective_chat.id, "buscar_setor", update.effective_user)
    await update.callback_query.answer()
    keyboard = []
    row = []
    for sector in SECTOR_NAMES:
        row.append(InlineKeyboardButton(sector, callback_data=f"sector:{sector}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("🔙 Menu Principal", callback_data="send_menu")])
    context.user_data["analysis_source"] = "get_sectors"
    await update.callback_query.edit_message_text(
        "🏢 <b>Selecione um setor:</b>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.HTML,
    )


async def cb_get_sector_stocks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sector = update.callback_query.data.split(":", 1)[1]
    await update.callback_query.answer(f"Buscando {sector}...")
    back_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 Setores", callback_data="get_sectors")],
        [InlineKeyboardButton("🏠 Menu Principal", callback_data="send_menu")],
    ])
    try:
        normalized = SECTOR_NORMALIZE.get(sector.lower(), sector)
        tickers = get_fallback_peers(normalized)
        if not tickers:
            await update.callback_query.edit_message_text(
                f"❌ Setor '{sector}' não encontrado.",
                reply_markup=back_markup, parse_mode=ParseMode.HTML,
            )
            return

        async def _fetch(sym: str):
            def _get():
                fi = yf.Ticker(sym).fast_info
                return (
                    getattr(fi, "market_cap", None),
                    getattr(fi, "last_price", None),
                    getattr(fi, "previous_close", None),
                )
            try:
                cap, price, prev = await asyncio.to_thread(_get)
                chg = round((price - prev) / prev * 100, 2) if price and prev and prev > 0 else None
                return {"ticker": sym, "price": price, "change_pct": chg, "market_cap": float(cap) if cap else 0}
            except Exception:
                return None

        raw = await asyncio.gather(*[_fetch(sym) for sym in tickers[:12]])
        valid = [r for r in raw if r and r.get("market_cap", 0) > 0]
        top = sorted(valid, key=lambda x: x["market_cap"], reverse=True)[:10]

        if not top:
            await update.callback_query.edit_message_text(
                f"📊 Sem dados disponíveis para {sector}.",
                reply_markup=back_markup, parse_mode=ParseMode.HTML,
            )
            return

        keyboard = []
        for r in top:
            price = r.get("price")
            chg = r.get("change_pct")
            price_str = f"${price:.2f}" if price else "—"
            chg_str = ""
            if chg is not None:
                sign = "+" if chg >= 0 else ""
                chg_str = f"  {sign}{chg:.2f}%"
            label = f"{r['ticker']}  {price_str}{chg_str}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"analyze:{r['ticker']}")])
        keyboard.append([InlineKeyboardButton("🔙 Setores", callback_data="get_sectors")])
        keyboard.append([InlineKeyboardButton("🏠 Menu Principal", callback_data="send_menu")])

        context.user_data["analysis_source"] = f"sector:{sector}"
        await update.callback_query.edit_message_text(
            f"🏢 <b>{sector}</b>\n\n<i>Clique em um ativo para analisar:</i>",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await update.callback_query.edit_message_text(
            f"❌ Erro ao buscar setor: {e}",
            reply_markup=back_markup, parse_mode=ParseMode.HTML,
        )


async def cb_get_gainers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    _log(update.effective_chat.id, "maiores_altas", update.effective_user)
    await update.callback_query.answer("Buscando maiores altas...")
    context.user_data["analysis_source"] = "get_gainers"
    try:
        text, markup = await _build_movers_keyboard("gainers")
    except Exception as e:
        text = f"❌ Erro ao buscar dados: {e}"
        markup = _back_markup()
    await update.callback_query.edit_message_text(
        text, reply_markup=markup, parse_mode=ParseMode.HTML
    )


async def cb_get_losers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    _log(update.effective_chat.id, "maiores_baixas", update.effective_user)
    await update.callback_query.answer("Buscando maiores baixas...")
    context.user_data["analysis_source"] = "get_losers"
    try:
        text, markup = await _build_movers_keyboard("losers")
    except Exception as e:
        text = f"❌ Erro ao buscar dados: {e}"
        markup = _back_markup()
    await update.callback_query.edit_message_text(
        text, reply_markup=markup, parse_mode=ParseMode.HTML
    )


async def cb_get_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    _log(update.effective_chat.id, "resumo_dia", update.effective_user)
    await update.callback_query.answer()
    await update.callback_query.edit_message_text(
        "⏳ Buscando resumo do dia...", parse_mode=ParseMode.HTML
    )
    try:
        subject, body = await asyncio.to_thread(_fetch_gurufocus_body)
        news = _parse_stock_news(body)
        news = await translate_news_items(news)

        if "First Look" in subject:
            header = "🌅 <b>FIRST LOOK — Resumo da Manhã</b>"
        elif "Market Today" in subject:
            header = "🌙 <b>MARKET TODAY — Resumo do Dia</b>"
        else:
            header = "📰 <b>RESUMO DO DIA</b>"

        if not news:
            await update.callback_query.edit_message_text(
                "📰 Sem notícias disponíveis no momento.",
                reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
            )
            return

        items = [f"{i}. {item}" for i, item in enumerate(news, 1)]

        # Split into chunks that fit within Telegram's message limit
        chunks: list[str] = []
        current: list[str] = []
        for item in items:
            candidate = f"{header}\n\n" + "\n\n".join(current + [item])
            if len(candidate) > _MAX_MSG and current:
                chunks.append(f"{header}\n\n" + "\n\n".join(current))
                current = [item]
            else:
                current.append(item)
        if current:
            chunks.append(f"{header}\n\n" + "\n\n".join(current))

        # First chunk replaces the "buscando" message; extras are sent as follow-ups
        await update.callback_query.edit_message_text(
            chunks[0], parse_mode=ParseMode.HTML,
            reply_markup=None if len(chunks) > 1 else _back_markup(),
        )
        for chunk in chunks[1:-1]:
            await update.callback_query.message.reply_text(chunk, parse_mode=ParseMode.HTML)
        if len(chunks) > 1:
            await update.callback_query.message.reply_text(
                chunks[-1], reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        await update.callback_query.edit_message_text(
            f"❌ Erro ao buscar resumo: {e}",
            reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
        )


async def _do_analysis(ticker: str, wait_msg, result_markup=None) -> None:
    """Runs the full stock analysis and edits wait_msg with the result."""
    if result_markup is None:
        result_markup = _analysis_markup()
    try:
        try:
            peers = await asyncio.wait_for(get_peers(ticker), timeout=STEP_TIMEOUT)
        except Exception:
            peers = []

        try:
            snowflake_result = await asyncio.wait_for(
                get_snowflake_analysis(ticker, peers), timeout=STEP_TIMEOUT
            )
        except Exception as e:
            await wait_msg.edit_text(
                f"❌ Erro na análise de <b>{ticker}</b>: {e}",
                reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
            )
            return

        stock = yf.Ticker(ticker)
        try:
            info = stock.info
            price = _f(info.get("currentPrice") or info.get("regularMarketPrice"))

            if price is None and not (info.get("longName") or info.get("shortName")):
                await wait_msg.edit_text(
                    f"❌ <b>Ticker '{ticker}' não encontrado.</b>\n\n"
                    f"Verifique se o símbolo está correto.\n"
                    f"<i>Exemplos: AAPL, MSFT, KLAC, NVDA</i>",
                    reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
                )
                return

            company_name = info.get("longName") or info.get("shortName", ticker)
            sector = info.get("sector", "N/A")
            change_amount = _f(info.get("regularMarketChange"))
            prev_close_val = _f(info.get("previousClose"))
            price_data = {
                "current":    price,
                "change":     change_amount,
                "change_pct": (
                    round(change_amount / prev_close_val * 100, 2)
                    if change_amount is not None and prev_close_val
                    else None
                ),
                "market_cap": _fmt_large(info.get("marketCap")),
            }
            analysts = _fetch_analysts(price, info, stock)
        except Exception:
            await wait_msg.edit_text(
                f"❌ <b>Não foi possível buscar dados para '{ticker}'.</b>\n\n"
                f"Verifique o símbolo ou tente novamente.\n"
                f"<i>Exemplos: AAPL, MSFT, KLAC, NVDA</i>",
                reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
            )
            return

        try:
            earnings_history = _fetch_earnings_history(stock)
        except Exception:
            earnings_history = []

        text = format_telegram_analysis(
            ticker, company_name, sector, price_data,
            snowflake_result, analysts, earnings_history,
        )
        await wait_msg.edit_text(
            _truncate(text),
            reply_markup=result_markup,
            parse_mode=ParseMode.HTML,
        )

    except Exception as e:
        await wait_msg.edit_text(
            f"❌ Erro inesperado: {e}",
            reply_markup=_back_markup(), parse_mode=ParseMode.HTML,
        )


async def cb_analyze_ticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles clicks on stock buttons from gainers/losers/sector lists."""
    ticker = update.callback_query.data.split(":", 1)[1]
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return
    await update.callback_query.answer(f"Analisando {ticker}...")
    _log(update.effective_chat.id, f"analisar_acao:{ticker}", update.effective_user)
    source = context.user_data.get("analysis_source", "")
    if source == "get_gainers":
        result_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 Maiores Altas", callback_data="get_gainers")],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="send_menu")],
        ])
    elif source == "get_losers":
        result_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 Maiores Baixas", callback_data="get_losers")],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="send_menu")],
        ])
    elif source.startswith("sector:"):
        sector_name = source.split(":", 1)[1]
        result_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔙 {sector_name}", callback_data=f"sector:{sector_name}")],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="send_menu")],
        ])
    else:
        result_markup = _analysis_markup()
    wait_msg = await update.callback_query.message.reply_text(
        f"🔍 Analisando <b>{ticker}</b>...", parse_mode=ParseMode.HTML
    )
    await _do_analysis(ticker, wait_msg, result_markup=result_markup)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_new = _db_get_user(update.effective_chat.id) is None
    allowed, _ = _check_access(update.effective_chat.id, update.effective_user)
    if is_new:
        await _send_welcome(update)
        return
    if not allowed:
        await _send_access_denied(update)
        return

    if not context.user_data.get("awaiting_ticker"):
        await update.message.reply_text(
            "⚠️ Comando não reconhecido. Use os botões do menu para navegar.",
            reply_markup=_back_markup(),
            parse_mode=ParseMode.HTML,
        )
        return

    ticker = update.message.text.strip().upper()
    if not ticker or len(ticker) > 10 or not re.match(r"^[A-Z0-9.\-]+$", ticker):
        await update.message.reply_text(
            "⚠️ Digite um ticker válido (ex: AAPL, MSFT, NVDA).",
            reply_markup=_back_markup(),
            parse_mode=ParseMode.HTML,
        )
        return

    context.user_data["awaiting_ticker"] = False
    _log(update.effective_chat.id, f"analisar_acao:{ticker}", update.effective_user)
    wait_msg = await update.message.reply_text(
        f"🔍 Analisando <b>{ticker}</b>...", parse_mode=ParseMode.HTML
    )
    await _do_analysis(ticker, wait_msg)


async def cmd_liberar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /liberar <chat_id> [dias=30] [valor=9.90] — ativa/renova assinatura."""
    owner_id = os.getenv("OWNER_CHAT_ID", "")
    if not owner_id or str(update.effective_chat.id) != owner_id:
        return
    args = context.args or []
    if not args:
        await update.message.reply_text("Uso: /liberar <chat_id> [dias=30] [valor=9.90]")
        return
    try:
        target_id = int(args[0])
        days = int(args[1]) if len(args) > 1 else 30
        valor = float(args[2].replace(",", ".")) if len(args) > 2 else float(_MONTHLY_PRICE.replace(",", "."))
    except ValueError:
        await update.message.reply_text("❌ Valores inválidos. Uso: /liberar <chat_id> [dias] [valor]")
        return
    user = _db_get_user(target_id)
    if not user:
        await update.message.reply_text(f"❌ Usuário {target_id} não encontrado no banco.")
        return
    now = datetime.now(timezone.utc)
    current_sub = user.get("subscription_expires")
    base = datetime.fromisoformat(current_sub) if current_sub and datetime.fromisoformat(current_sub) > now else now
    expires = base + timedelta(days=days)
    _db_set_subscription(target_id, expires)
    _db_record_payment(target_id, valor, days)
    name = user.get("first_name") or str(target_id)
    await update.message.reply_text(
        f"✅ Acesso de <b>{name}</b> ({target_id}) liberado até <b>{expires.strftime('%d/%m/%Y')}</b>.\n"
        f"💰 Pagamento registrado: R$ {valor:.2f} ({days} dias)",
        parse_mode=ParseMode.HTML,
    )
    try:
        await context.bot.send_message(
            chat_id=target_id,
            text=(
                f"✅ <b>Seu acesso foi liberado!</b>\n\n"
                f"Você tem acesso ao bot até <b>{expires.strftime('%d/%m/%Y')}</b>.\n"
                f"Obrigado por assinar! 🚀"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


async def cmd_ajustar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /ajustar <chat_id> <DD/MM/AAAA> — sobrescreve data de expiração sem registrar pagamento."""
    owner_id = os.getenv("OWNER_CHAT_ID", "")
    if not owner_id or str(update.effective_chat.id) != owner_id:
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Uso: /ajustar <chat_id> <DD/MM/AAAA>")
        return
    try:
        target_id = int(args[0])
        expires = datetime.strptime(args[1], "%d/%m/%Y").replace(tzinfo=timezone.utc)
    except ValueError:
        await update.message.reply_text("❌ Data inválida. Use o formato DD/MM/AAAA (ex: 30/10/2026)")
        return
    user = _db_get_user(target_id)
    if not user:
        await update.message.reply_text(f"❌ Usuário {target_id} não encontrado no banco.")
        return
    _db_set_subscription(target_id, expires)
    name = user.get("first_name") or str(target_id)
    await update.message.reply_text(
        f"✅ Data de expiração de <b>{name}</b> ({target_id}) ajustada para <b>{expires.strftime('%d/%m/%Y')}</b>.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_usuarios(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /usuarios — lista todos os usuários e seus status."""
    owner_id = os.getenv("OWNER_CHAT_ID", "")
    if not owner_id or str(update.effective_chat.id) != owner_id:
        return
    users = _db_list_users()
    if not users:
        await update.message.reply_text("Nenhum usuário cadastrado ainda.")
        return
    now = datetime.now(timezone.utc)
    lines = ["👥 <b>Usuários cadastrados:</b>\n"]
    for u in users:
        chat_id = u["chat_id"]
        name = u.get("first_name") or ""
        uname = u.get("username") or ""
        name_str = name + (f" (@{uname})" if uname else "")
        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_exp_str = u.get("subscription_expires")
        if sub_exp_str:
            sub_exp = datetime.fromisoformat(sub_exp_str)
            if now <= sub_exp:
                status = f"✅ assinante até {sub_exp.strftime('%d/%m/%Y')}"
            else:
                status = "❌ assinatura expirada"
        elif now <= trial_exp:
            days_left = max(1, (trial_exp - now).days + 1)
            status = f"⏱ trial ({days_left}d restantes)"
        else:
            status = "🔒 trial expirado"
        lines.append(f"<code>{chat_id}</code> {name_str}\n   {status}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_relatorio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /relatorio — resumo de usuários, interações e breakdown por ação."""
    owner_id = os.getenv("OWNER_CHAT_ID", "")
    if not owner_id or str(update.effective_chat.id) != owner_id:
        return

    users = _db_list_users()
    now = datetime.now(timezone.utc)

    # Parse log file → {chat_id: {action: count}}
    log_counts: dict[str, dict[str, int]] = {}
    if os.path.exists(_LOG_FILE):
        with open(_LOG_FILE) as f:
            for line in f:
                parts = [p.strip() for p in line.strip().split("|")]
                if len(parts) == 5:
                    cid, action = parts[2], parts[4]
                elif len(parts) == 4:
                    cid, action = parts[2], parts[3]
                else:
                    continue
                bucket = log_counts.setdefault(cid, {})
                # Group analisar_acao:TICKER under one key
                key = "analisar_acao" if action.startswith("analisar_acao") else action
                bucket[key] = bucket.get(key, 0) + 1

    _ACTION_LABEL = {
        "analisar_acao": "📈 Análises",
        "maiores_altas":  "🔥 Maiores altas",
        "maiores_baixas": "📉 Maiores baixas",
        "buscar_setor":   "🏢 Buscar setor",
        "resumo_dia":     "📰 Resumo do dia",
        "/start":         "🚀 /start",
        "menu_principal": "🏠 Menu",
    }

    # Summary counts
    ativos = expirados = trials = 0
    for u in users:
        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_str = u.get("subscription_expires")
        if sub_str and datetime.fromisoformat(sub_str) > now:
            ativos += 1
        elif now <= trial_exp:
            trials += 1
        else:
            expirados += 1

    header = (
        "📊 <b>RELATÓRIO</b>\n\n"
        f"✅ Assinantes ativos: <b>{ativos}</b>\n"
        f"⏱ Em trial: <b>{trials}</b>\n"
        f"🔒 Expirados: <b>{expirados}</b>\n"
        f"👥 Total: <b>{len(users)}</b>"
    )

    # Per-user blocks
    blocks = [header]
    for u in users:
        chat_id = u["chat_id"]
        name = u.get("first_name") or ""
        uname = u.get("username") or ""
        name_str = name + (f" (@{uname})" if uname else "") or str(chat_id)

        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_str = u.get("subscription_expires")
        if sub_str:
            sub_exp = datetime.fromisoformat(sub_str)
            status = (
                f"✅ ativo até {sub_exp.strftime('%d/%m/%Y')}"
                if now <= sub_exp else "❌ assinatura expirada"
            )
        elif now <= trial_exp:
            days_left = max(1, (trial_exp - now).days + 1)
            status = f"⏱ trial ({days_left}d restantes)"
        else:
            status = "🔒 trial expirado"

        counts = log_counts.get(str(chat_id), {})
        total = sum(counts.values())
        detail_lines = []
        for key in ["analisar_acao", "maiores_altas", "maiores_baixas", "resumo_dia", "buscar_setor"]:
            if counts.get(key):
                detail_lines.append(f"  {_ACTION_LABEL[key]}: {counts[key]}")

        pagamentos = _db_get_payments(chat_id)
        total_pago = sum(p["valor"] for p in pagamentos)
        pag_line = ""
        if pagamentos:
            ultimo = datetime.fromisoformat(pagamentos[-1]["data_pagamento"]).strftime("%d/%m/%Y")
            pag_line = f"\n  💰 {len(pagamentos)}x pag. — R$ {total_pago:.2f} total — último: {ultimo}"

        block = (
            f"\n─────────────────\n"
            f"<b>{name_str}</b>\n"
            f"  {status}"
            f"{pag_line}\n"
            f"  Total de interações: {total}"
        )
        if detail_lines:
            block += "\n" + "\n".join(detail_lines)
        blocks.append(block)

    # Send respecting Telegram's 4096-char limit
    msg = ""
    for block in blocks:
        if len(msg) + len(block) > _MAX_MSG:
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
            msg = block
        else:
            msg += block
    if msg:
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# Canal Telegram — postagens agendadas
# ---------------------------------------------------------------------------

_CHANNEL_CTA = "\n\n🤖 Análise completa: @RadarDeAtivosBot"


async def _channel_post_movers(bot) -> None:
    channel = os.getenv("TELEGRAM_CHANNEL_ID", "")
    if not channel:
        return
    try:
        gainers, losers = await asyncio.gather(
            asyncio.to_thread(_yf_screen_movers, "gainers", 5),
            asyncio.to_thread(_yf_screen_movers, "losers", 5),
        )
        lines = ["🔥 <b>MAIORES ALTAS DO DIA</b>", ""]
        for r in gainers or []:
            pct = r.get("change_pct") or 0
            sign = "+" if pct >= 0 else ""
            lines.append(f"<b>{r['ticker']}</b>  ${r['price']:.2f}  {sign}{pct:.2f}%")
        lines += ["", "📉 <b>MAIORES BAIXAS DO DIA</b>", ""]
        for r in losers or []:
            pct = r.get("change_pct") or 0
            sign = "+" if pct >= 0 else ""
            lines.append(f"<b>{r['ticker']}</b>  ${r['price']:.2f}  {sign}{pct:.2f}%")
        lines.append(_CHANNEL_CTA)
        await bot.send_message(chat_id=channel, text="\n".join(lines), parse_mode=ParseMode.HTML)
    except Exception as e:
        print(f"[canal] Erro ao postar movers: {e}", flush=True)


_news_cache: dict = {}


async def _get_translated_news(expected_keyword: str) -> tuple[str, list[str]]:
    """Busca o email do GuruFocus e devolve (assunto, notícias traduzidas).

    Devolve lista vazia se o assunto não contém expected_keyword. O resultado é
    reaproveitado entre o canal do Telegram e o grupo do WhatsApp para traduzir só uma vez.
    """
    subject, body = await asyncio.to_thread(_fetch_gurufocus_body)
    if expected_keyword not in subject:
        print(f"[canal] Email '{subject}' não contém '{expected_keyword}' — pulando notícias.", flush=True)
        return subject, []
    key = (subject, hash(body))
    if _news_cache.get("key") == key:
        return subject, _news_cache["news"]
    news = _parse_stock_news(body)
    if news:
        news = await translate_news_items(news)
        news = [item if len(item) <= 500 else item[:497] + "…" for item in news]
    _news_cache.update(key=key, news=news)
    return subject, news


async def _channel_post_news(bot, expected_keyword: str) -> None:
    """Posts news if the email subject contains expected_keyword ('First Look' or 'Market Today')."""
    channel = os.getenv("TELEGRAM_CHANNEL_ID", "")
    if not channel:
        return
    try:
        subject, news = await _get_translated_news(expected_keyword)
        if not news:
            return

        if "First Look" in subject:
            header = "🌅 <b>FIRST LOOK — Resumo da Manhã</b>"
        elif "Market Today" in subject:
            header = "🌙 <b>MARKET TODAY — Resumo do Dia</b>"
        else:
            header = "📰 <b>RESUMO DO DIA</b>"

        items = [f"{i}. {item}" for i, item in enumerate(news, 1)]
        chunks: list[str] = []
        current: list[str] = []
        limit = _MAX_MSG - len(_CHANNEL_CTA)
        for item in items:
            candidate = f"{header}\n\n" + "\n\n".join(current + [item])
            if len(candidate) > limit and current:
                chunks.append(f"{header}\n\n" + "\n\n".join(current))
                current = [item]
            else:
                current.append(item)
        if current:
            last = f"{header}\n\n" + "\n\n".join(current) + _CHANNEL_CTA
            chunks.append(last)

        for chunk in chunks:
            await bot.send_message(chat_id=channel, text=chunk, parse_mode=ParseMode.HTML)
    except Exception as e:
        print(f"[canal] Erro ao postar notícias: {e}", flush=True)


async def _whatsapp_group_post(news_keyword: Optional[str]) -> None:
    """Posta no grupo do WhatsApp (se WHATSAPP_GROUP_ID estiver configurado); falhas não afetam o canal."""
    if not os.getenv("WHATSAPP_GROUP_ID", "").strip():
        return
    try:
        if news_keyword:
            await wa_post_news(news_keyword)
        await wa_post_movers()
        print("[grupo] Postagem no WhatsApp concluída.", flush=True)
    except Exception as e:
        print(f"[grupo] Erro ao postar no WhatsApp: {e}", flush=True)


_br_holidays = holidays.Brazil()


def _is_market_day() -> bool:
    """Retorna False em fins de semana e feriados nacionais brasileiros."""
    today = datetime.now(tz=timezone(timedelta(hours=-3))).date()
    if today.weekday() >= 5:  # 5=sábado, 6=domingo
        return False
    if today in _br_holidays:
        return False
    return True


async def job_morning(context: ContextTypes.DEFAULT_TYPE) -> None:
    """10h30 BRT (13h30 UTC): First Look + maiores altas/baixas."""
    if not _is_market_day():
        print("[canal] Job manhã ignorado (FDS/feriado).", flush=True)
        return
    print("[canal] Job manhã iniciado.", flush=True)
    await _channel_post_news(context.bot, "First Look")
    await _channel_post_movers(context.bot)
    await _whatsapp_group_post("First Look")


async def job_midday(context: ContextTypes.DEFAULT_TYPE) -> None:
    """12h BRT (15h UTC): maiores altas/baixas."""
    if not _is_market_day():
        print("[canal] Job meio-dia ignorado (FDS/feriado).", flush=True)
        return
    print("[canal] Job meio-dia iniciado.", flush=True)
    await _channel_post_movers(context.bot)
    await _whatsapp_group_post(None)


async def job_evening(context: ContextTypes.DEFAULT_TYPE) -> None:
    """20h30 BRT (23h30 UTC): Market Today + maiores altas/baixas."""
    if not _is_market_day():
        print("[canal] Job tarde ignorado (FDS/feriado).", flush=True)
        return
    print("[canal] Job tarde iniciado.", flush=True)
    await _channel_post_news(context.bot, "Market Today")
    await _channel_post_movers(context.bot)
    await _whatsapp_group_post("Market Today")


# ---------------------------------------------------------------------------
# FastAPI lifespan — bot startup / shutdown
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _tg_app
    _db_init()
    wa_db_init()
    await wa_configure_webhook()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if token:
        _tg_app = (
            Application.builder()
            .token(token)
            .defaults(Defaults(protect_content=False))
            .updater(None)
            .build()
        )
        _tg_app.add_handler(CommandHandler("start",    cmd_start))
        _tg_app.add_handler(CommandHandler("stats",    cmd_stats))
        _tg_app.add_handler(CommandHandler("liberar",   cmd_liberar))
        _tg_app.add_handler(CommandHandler("ajustar",   cmd_ajustar))
        _tg_app.add_handler(CommandHandler("usuarios",  cmd_usuarios))
        _tg_app.add_handler(CommandHandler("relatorio", cmd_relatorio))
        _tg_app.add_handler(CallbackQueryHandler(cb_send_menu,        pattern="^send_menu$"))
        _tg_app.add_handler(CallbackQueryHandler(cb_ask_ticker,       pattern="^ask_ticker$"))
        _tg_app.add_handler(CallbackQueryHandler(cb_get_gainers,      pattern="^get_gainers$"))
        _tg_app.add_handler(CallbackQueryHandler(cb_get_losers,       pattern="^get_losers$"))
        _tg_app.add_handler(CallbackQueryHandler(cb_get_sectors,      pattern="^get_sectors$"))
        _tg_app.add_handler(CallbackQueryHandler(cb_get_sector_stocks, pattern="^sector:"))
        _tg_app.add_handler(CallbackQueryHandler(cb_analyze_ticker,   pattern="^analyze:"))
        _tg_app.add_handler(CallbackQueryHandler(cb_get_summary,      pattern="^get_summary$"))
        _tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

        # Scheduled channel jobs (BRT = UTC-3)
        if os.getenv("TELEGRAM_CHANNEL_ID", "") or os.getenv("WHATSAPP_GROUP_ID", "").strip():
            _tg_app.job_queue.run_daily(job_morning, time=dt_time(13, 30, tzinfo=timezone.utc))  # 10h30 BRT
            _tg_app.job_queue.run_daily(job_midday,  time=dt_time(15,  0, tzinfo=timezone.utc))  # 12h00 BRT
            _tg_app.job_queue.run_daily(job_evening, time=dt_time(23, 30, tzinfo=timezone.utc))  # 20h30 BRT
            print("[canal] Jobs agendados: 10h30, 12h00, 20h30 BRT.", flush=True)

        await _tg_app.initialize()
        webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL", "").rstrip("/")
        if webhook_url:
            _secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip() or None
            await _tg_app.bot.set_webhook(
                url=f"{webhook_url}/webhook/telegram",
                secret_token=_secret,
            )
            print(f"[telegram] Webhook configurado: {webhook_url}/webhook/telegram")
        await _tg_app.start()
        print("[telegram] Bot iniciado.")
    else:
        print("[telegram] TELEGRAM_BOT_TOKEN não configurado — bot desativado.")
    yield
    if _tg_app:
        await _tg_app.stop()
        await _tg_app.shutdown()
        print("[telegram] Bot encerrado.")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Stock Analysis API - Mobile",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    """Receives Telegram updates via webhook."""
    if not _tg_app:
        raise HTTPException(status_code=503, detail="Telegram bot não configurado.")

    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if secret:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header_secret != secret:
            raise HTTPException(status_code=403, detail="Token inválido.")

    data = await request.json()
    update = Update.de_json(data, _tg_app.bot)
    await _tg_app.process_update(update)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/analyze/{ticker}")
async def analyze(ticker: str):
    """Full JSON analysis for the desktop frontend."""
    ticker = ticker.strip().upper()
    if not ticker or len(ticker) > 10:
        raise HTTPException(status_code=400, detail="Ticker inválido.")

    try:
        peers = await asyncio.wait_for(get_peers(ticker), timeout=STEP_TIMEOUT)
    except Exception as e:
        peers = []
        print(f"Erro ao buscar peers: {e}")

    try:
        snowflake_result = await asyncio.wait_for(
            get_snowflake_analysis(ticker, peers),
            timeout=STEP_TIMEOUT,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Erro na análise: {str(e)}")

    company_name = ticker
    sector = "N/A"
    industry = "N/A"
    price_data = {"current": None, "currency": "USD"}
    analysts = {}
    history = []

    try:
        stock = yf.Ticker(ticker)
        info = stock.info
        company_name = info.get("longName") or info.get("shortName", ticker)
        sector = info.get("sector", "N/A")
        industry = info.get("industry", "N/A")
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        price_data = _fetch_price_data(info)
        analysts = _fetch_analysts(_f(price), info)

        try:
            hist_df = stock.history(period="1y")
            if not hist_df.empty:
                for dt, row in hist_df.iterrows():
                    history.append({
                        "date": dt.strftime("%Y-%m-%d"),
                        "close": round(float(row["Close"]), 2),
                        "volume": int(row["Volume"]),
                    })
        except Exception as e:
            print(f"Erro ao buscar histórico: {e}")

    except Exception as e:
        print(f"Erro ao buscar dados básicos: {e}")

    return {
        "ticker": ticker,
        "company_name": company_name,
        "sector": sector,
        "industry": industry,
        "price": price_data,
        "analysts": analysts,
        "snowflake": snowflake_result,
        "history": history,
        "peers": peers,
        "sources": ["Yahoo Finance"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/telegram/analyze/{ticker}")
async def telegram_analyze(ticker: str):
    """Returns HTML-formatted analysis text ready for Telegram."""
    ticker = ticker.strip().upper()
    if not ticker or len(ticker) > 10:
        raise HTTPException(status_code=400, detail="Ticker inválido.")

    try:
        peers = await asyncio.wait_for(get_peers(ticker), timeout=STEP_TIMEOUT)
    except Exception:
        peers = []

    try:
        snowflake_result = await asyncio.wait_for(
            get_snowflake_analysis(ticker, peers),
            timeout=STEP_TIMEOUT,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Erro na análise: {str(e)}")

    company_name = ticker
    sector = "N/A"
    price_data: dict = {}
    analysts: dict = {}
    earnings_history: list = []

    stock = yf.Ticker(ticker)
    try:
        info = stock.info
        price = _f(info.get("currentPrice") or info.get("regularMarketPrice"))

        if price is None and not (info.get("longName") or info.get("shortName")):
            error_text = (
                f"❌ <b>Ticker '{ticker}' não encontrado.</b>\n\n"
                f"Verifique se o símbolo está correto.\n"
                f"<i>Exemplos: AAPL, MSFT, KLAC, NVDA</i>"
            )
            return {"ticker": ticker, "text": error_text, "parse_mode": "HTML"}

        company_name = info.get("longName") or info.get("shortName", ticker)
        sector = info.get("sector", "N/A")
        change_amount = _f(info.get("regularMarketChange"))
        prev_close_val = _f(info.get("previousClose"))
        price_data = {
            "current":    price,
            "change":     change_amount,
            "change_pct": (
                round(change_amount / prev_close_val * 100, 2)
                if change_amount is not None and prev_close_val
                else None
            ),
            "market_cap": _fmt_large(info.get("marketCap")),
        }
        analysts = _fetch_analysts(price, info, stock)
    except Exception as e:
        print(f"Erro ao buscar dados básicos: {e}")
        error_text = (
            f"❌ <b>Não foi possível buscar dados para '{ticker}'.</b>\n\n"
            f"Verifique se o símbolo está correto ou tente novamente.\n"
            f"<i>Exemplos: AAPL, MSFT, KLAC, NVDA</i>"
        )
        return {"ticker": ticker, "text": error_text, "parse_mode": "HTML"}

    try:
        earnings_history = _fetch_earnings_history(stock)
    except Exception as e:
        print(f"Erro ao buscar earnings history: {e}")

    text = format_telegram_analysis(
        ticker, company_name, sector, price_data, snowflake_result, analysts, earnings_history
    )

    return {"ticker": ticker, "text": text, "parse_mode": "HTML"}


@app.get("/api/market/movers")
async def market_movers(type: str = "gainers", limit: int = 5):
    if type not in ("gainers", "losers"):
        raise HTTPException(status_code=400, detail="type deve ser 'gainers' ou 'losers'")
    limit = max(1, min(15, limit))

    try:
        results = await asyncio.to_thread(_yf_screen_movers, type, limit)
        return {
            "type":    type,
            "date":    datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "results": results,
            "empty":   len(results) == 0,
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[movers] erro screener: {e}")
        raise HTTPException(status_code=502, detail=f"Erro ao buscar movers: {str(e)}")


@app.get("/api/market/sectors")
async def market_sectors_list():
    return {"sectors": SECTOR_NAMES}


@app.get("/api/market/sector/{sector_name}")
async def market_sector_stocks(sector_name: str, limit: int = 10):
    normalized = SECTOR_NORMALIZE.get(sector_name.lower(), sector_name)
    tickers = get_fallback_peers(normalized)
    if not tickers:
        raise HTTPException(status_code=404, detail=f"Setor '{sector_name}' não encontrado.")

    limit = max(1, min(10, limit))

    async def _fetch(sym: str):
        def _get():
            fi = yf.Ticker(sym).fast_info
            return (
                getattr(fi, "market_cap", None),
                getattr(fi, "last_price", None),
                getattr(fi, "previous_close", None),
            )
        try:
            cap, price, prev = await asyncio.to_thread(_get)
            chg = round((price - prev) / prev * 100, 2) if price and prev and prev > 0 else None
            return {
                "ticker":         sym,
                "price":          round(float(price), 2) if price else None,
                "change_pct":     chg,
                "market_cap":     float(cap) if cap else 0,
                "market_cap_fmt": _fmt_large(cap),
            }
        except Exception:
            return None

    raw = await asyncio.gather(*[_fetch(sym) for sym in tickers])
    valid = [r for r in raw if r and r.get("market_cap", 0) > 0]
    top = sorted(valid, key=lambda x: x["market_cap"], reverse=True)[:limit]
    for s in top:
        s.pop("market_cap", None)

    return {"sector": normalized, "results": top}


@app.get("/api/market/summary")
async def market_summary():
    try:
        subject, body = await asyncio.to_thread(_fetch_gurufocus_body)
        news = _parse_stock_news(body)

        if "First Look" in subject:
            email_type = "First Look"
        elif "Market Today" in subject:
            email_type = "Market Today"
        else:
            email_type = "GuruFocus"

        return {
            "date":       datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "email_type": email_type,
            "subject":    subject,
            "news":       news,
            "empty":      len(news) == 0,
        }

    except Exception as e:
        print(f"[summary] erro: {e}")
        raise HTTPException(status_code=502, detail=str(e))


# ---------------------------------------------------------------------------
# WhatsApp webhook (uazapi)
# ---------------------------------------------------------------------------

@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request):
    """Receives incoming WhatsApp messages from uazapi. Always answers 200 immediately."""
    try:
        data = await request.json()
        expected = os.getenv("UAZAPI_TOKEN", "")
        if expected and not hmac.compare_digest(str(data.get("token", "")), expected):
            print("[whatsapp] Webhook com token diferente do configurado — ignorado.", flush=True)
            return {"status": "ok"}
        msg = parse_uazapi_message(data)
        if msg:
            asyncio.create_task(process_wa_message(msg["phone"], msg["text"], msg["jid"]))
    except Exception as e:
        print(f"[whatsapp] Erro ao processar webhook: {e}", flush=True)
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
