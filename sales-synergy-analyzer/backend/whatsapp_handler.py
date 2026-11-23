"""
WhatsApp bot handler using WAHA (WhatsApp HTTP API, self-hosted).
"""
import asyncio
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
import yfinance as yf

from services.snowflake_service import get_snowflake_analysis, get_peers, get_fallback_peers

# ---------------------------------------------------------------------------
# State management (in-memory, keyed by phone number)
# ---------------------------------------------------------------------------

_WA_STATE: dict[str, dict] = {}
_STEP_TIMEOUT = 30

SECTOR_NAMES = [
    "Technology", "Healthcare", "Financial Services",
    "Consumer Cyclical", "Communication Services",
    "Energy", "Industrials", "Consumer Defensive",
    "Utilities", "Real Estate", "Basic Materials",
]

SECTOR_NORMALIZE = {
    "technology": "Technology",
    "healthcare": "Healthcare",
    "financial services": "Financial Services",
    "consumer cyclical": "Consumer Cyclical",
    "communication services": "Communication Services",
    "energy": "Energy",
    "industrials": "Industrials",
    "consumer defensive": "Consumer Defensive",
    "utilities": "Utilities",
    "real estate": "Real Estate",
    "basic materials": "Basic Materials",
}


def _get_state(phone: str) -> dict:
    if phone not in _WA_STATE:
        _WA_STATE[phone] = {"state": "idle", "analysis_source": "", "options": [], "sector": ""}
    return _WA_STATE[phone]


def _set_state(phone: str, **kwargs) -> None:
    _get_state(phone).update(kwargs)


# ---------------------------------------------------------------------------
# DB — WhatsApp access control
# ---------------------------------------------------------------------------

_LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")
_DB_FILE = os.path.join(_LOG_DIR, "users.db")
_TRIAL_DAYS = 7


def wa_db_init() -> None:
    os.makedirs(_LOG_DIR, exist_ok=True)
    con = sqlite3.connect(_DB_FILE)
    con.execute("""
        CREATE TABLE IF NOT EXISTS wa_users (
            phone                TEXT PRIMARY KEY,
            first_seen           TEXT NOT NULL,
            trial_expires        TEXT NOT NULL,
            subscription_expires TEXT
        )
    """)
    con.commit()
    con.close()


def _wa_db_get_user(phone: str) -> Optional[dict]:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM wa_users WHERE phone = ?", (phone,)).fetchone()
        con.close()
        return dict(row) if row else None
    except Exception:
        return None


def _wa_db_register(phone: str) -> None:
    now = datetime.now(timezone.utc)
    trial_expires = now + timedelta(days=_TRIAL_DAYS)
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute(
            "INSERT OR IGNORE INTO wa_users (phone, first_seen, trial_expires) VALUES (?, ?, ?)",
            (phone, now.isoformat(), trial_expires.isoformat()),
        )
        con.commit()
        con.close()
    except Exception:
        pass


def _wa_check_access(phone: str) -> tuple[bool, str]:
    user = _wa_db_get_user(phone)
    if not user:
        all_users = _wa_db_list_users()
        matched = next((u for u in all_users if _wa_phones_match(phone, u["phone"])), None)
        if matched:
            user = matched
        else:
            _wa_db_register(phone)
            return True, f"trial:{_TRIAL_DAYS}"
    now = datetime.now(timezone.utc)
    trial_exp = datetime.fromisoformat(user["trial_expires"])
    if now <= trial_exp:
        days_left = max(1, (trial_exp - now).days + 1)
        return True, f"trial:{days_left}"
    sub_str = user.get("subscription_expires")
    if sub_str:
        sub_exp = datetime.fromisoformat(sub_str)
        if now <= sub_exp:
            return True, "active"
    return False, "expired"


def wa_db_set_subscription(phone: str, expires: datetime) -> None:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute(
            "UPDATE wa_users SET subscription_expires=? WHERE phone=?",
            (expires.isoformat(), phone),
        )
        con.commit()
        con.close()
    except Exception:
        pass


def _wa_db_list_users() -> list[dict]:
    try:
        con = sqlite3.connect(_DB_FILE)
        con.row_factory = sqlite3.Row
        rows = con.execute("SELECT * FROM wa_users ORDER BY first_seen DESC").fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _wa_stats_text() -> str:
    users = _wa_db_list_users()
    now = datetime.now(timezone.utc)
    ativos = trials = expirados = 0
    for u in users:
        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_str = u.get("subscription_expires")
        if sub_str and datetime.fromisoformat(sub_str) > now:
            ativos += 1
        elif now <= trial_exp:
            trials += 1
        else:
            expirados += 1
    return (
        "📊 *Radar de Ativos — WhatsApp*\n\n"
        f"✅ Assinantes ativos: *{ativos}*\n"
        f"⏱ Em trial: *{trials}*\n"
        f"🔒 Expirados: *{expirados}*\n"
        f"👥 Total: *{len(users)}*"
    )


def _wa_relatorio_text() -> str:
    users = _wa_db_list_users()
    now = datetime.now(timezone.utc)
    lines = [_wa_stats_text(), ""]
    for u in users:
        phone = u["phone"]
        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_str = u.get("subscription_expires")
        if sub_str and datetime.fromisoformat(sub_str) > now:
            status = "✅ Ativo"
            exp_date = datetime.fromisoformat(sub_str).strftime("%d/%m/%Y")
        elif now <= trial_exp:
            status = "⏱ Trial"
            exp_date = trial_exp.strftime("%d/%m/%Y")
        else:
            status = "🔒 Expirado"
            exp_date = trial_exp.strftime("%d/%m/%Y")
        first = datetime.fromisoformat(u["first_seen"]).strftime("%d/%m/%Y")
        lines.append(f"+{phone} | {status} até {exp_date} | desde {first}")
    return "\n".join(lines)


def _wa_phones_match(phone: str, owner: str) -> bool:
    """Compare phones tolerating the Brazilian 9th-digit omission in webhooks."""
    p = phone.replace("+", "").replace(" ", "")
    o = owner.replace("+", "").replace(" ", "")
    if p == o:
        return True
    # Webhook may drop the 9th digit: 5585 9XXXXXXX → 5585 XXXXXXX
    if len(p) == 12 and len(o) == 13 and o.startswith("55"):
        return p == o[:4] + o[5:]
    if len(o) == 12 and len(p) == 13 and p.startswith("55"):
        return o == p[:4] + p[5:]
    return False


async def _wa_handle_admin(phone: str, text: str) -> bool:
    owner = os.getenv("WHATSAPP_OWNER_PHONE", "")
    if not owner or not _wa_phones_match(phone, owner):
        return False
    cmd = text.strip().lower()
    if cmd in ("/stats", "stats"):
        await wa_send_text(phone, _wa_stats_text())
        return True
    if cmd in ("/relatorio", "relatorio", "/relatório", "relatório"):
        await wa_send_text(phone, _wa_relatorio_text())
        return True
    if cmd in ("/usuarios", "usuarios", "/usuários", "usuários"):
        users = _wa_db_list_users()
        now = datetime.now(timezone.utc)
        lines = [f"👥 *Usuários ({len(users)})*\n"]
        for u in users:
            trial_exp = datetime.fromisoformat(u["trial_expires"])
            sub_str = u.get("subscription_expires")
            if sub_str and datetime.fromisoformat(sub_str) > now:
                status = "✅"
            elif now <= trial_exp:
                status = "⏱"
            else:
                status = "🔒"
            lines.append(f"{status} +{u['phone']}")
        await wa_send_text(phone, "\n".join(lines))
        return True
    if cmd.startswith("/liberar ") or cmd.startswith("liberar "):
        parts = text.strip().split()
        if len(parts) >= 2:
            target_raw = parts[1].replace("+", "")
            days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
            all_users = _wa_db_list_users()
            matched = next((u for u in all_users if _wa_phones_match(target_raw, u["phone"])), None)
            target = matched["phone"] if matched else target_raw
            expires = datetime.now(timezone.utc) + timedelta(days=days)
            wa_db_set_subscription(target, expires)
            await wa_send_text(phone, f"✅ +{target} liberado por {days} dias (até {expires.strftime('%d/%m/%Y')}).")
        return True
    return False


# ---------------------------------------------------------------------------
# WAHA API helpers
# ---------------------------------------------------------------------------

def _waha_url() -> str:
    return os.getenv("WAHA_URL", "http://waha:3000")


def _waha_headers() -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("WAHA_API_KEY", "")
    if api_key:
        headers["X-Api-Key"] = api_key
    return headers


def _waha_chat_id(phone: str) -> str:
    """Convert bare phone number to WAHA chatId format."""
    phone = phone.replace("+", "").replace(" ", "").strip()
    if phone.endswith("@c.us") or phone.endswith("@g.us"):
        return phone
    return f"{phone}@c.us"


async def _waha_post(endpoint: str, payload: dict) -> None:
    if os.getenv("WHATSAPP_ENV", "prod").lower() == "local":
        print(f"[whatsapp:LOCAL] {endpoint} -> {payload}", flush=True)
        return
    url = f"{_waha_url()}{endpoint}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, headers=_waha_headers(), json=payload)
        if not resp.is_success:
            print(f"[whatsapp] WAHA error {resp.status_code}: {resp.text}", flush=True)
        resp.raise_for_status()


async def wa_send_text(phone: str, text: str) -> None:
    await _waha_post("/api/sendText", {
        "chatId": _waha_chat_id(phone),
        "text": text[:4096],
        "session": "default",
    })


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def _f(v) -> Optional[float]:
    try:
        return round(float(v), 2) if v is not None else None
    except Exception:
        return None


def _fmt_large(v) -> Optional[str]:
    try:
        n = float(v)
        if n >= 1_000_000_000_000:
            return f"{n/1e12:.2f}T"
        if n >= 1_000_000_000:
            return f"{n/1e9:.2f}B"
        if n >= 1_000_000:
            return f"{n/1e6:.2f}M"
        return f"{n:,.0f}"
    except Exception:
        return None


def _score_bar(score: int, max_score: int, width: int = 10) -> str:
    filled = round(score / max_score * width) if max_score > 0 else 0
    return "█" * filled + "░" * (width - filled)


def _truncate(text: str, max_len: int = 4000) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len - 30] + "\n\n_[Mensagem truncada]_"


# ---------------------------------------------------------------------------
# WhatsApp analysis formatter
# ---------------------------------------------------------------------------

def format_wa_analysis(
    ticker: str,
    company_name: str,
    sector: str,
    price_data: dict,
    snowflake: dict,
    analysts: dict,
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
        f"*📊 {ticker} — {company_name}*",
        f"💵 *${price:.2f}*{change_str}" if price else "💵 Preço indisponível",
    ]
    if sector and sector not in ("N/A", ""):
        cap_str = f" | Mkt Cap: {market_cap}" if market_cap else ""
        lines.append(f"Setor: {sector}{cap_str}")

    if snowflake:
        lines += ["", "*❄️ ANÁLISE SNOWFLAKE*"]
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
            lines.append(f"`{label:<13} {icon} {score}/{max_s}  {bar}`")
        if total_max > 0:
            pct = round(total_score / total_max * 100)
            lines.append(f"\n*Total: {total_score}/{total_max} ({pct}%)*")

    pt = analysts.get("price_target", {})
    mean = pt.get("mean")
    recommendation = analysts.get("recommendation", "")
    n_analysts = analysts.get("number_of_analysts")
    rec_breakdown = analysts.get("rec_breakdown")

    if mean:
        lines += ["", "*🎯 PRICE TARGET (Consenso)*"]
        upside_str = ""
        if price:
            upside_pct = (mean - price) / price * 100
            sign = "+" if upside_pct >= 0 else ""
            upside_str = f"  ({sign}{upside_pct:.1f}% upside)"
        lines.append(f"Médio: ${mean:.2f}{upside_str}")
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

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Market data helpers
# ---------------------------------------------------------------------------

def _fetch_analysts_wa(price: Optional[float], info: dict, stock=None) -> dict:
    result = {
        "price_target": {
            "current": price,
            "mean": _f(info.get("targetMeanPrice")),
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
                    result["rec_breakdown"] = {"count": count, "total": total}
        except Exception:
            pass
    return result


async def _do_wa_analysis(phone: str, ticker: str) -> None:
    """Run full stock analysis and send result to the given WhatsApp phone number."""
    await wa_send_text(phone, f"🔍 Analisando *{ticker}*...")

    try:
        try:
            peers = await asyncio.wait_for(get_peers(ticker), timeout=_STEP_TIMEOUT)
        except Exception:
            peers = []

        try:
            snowflake_result = await asyncio.wait_for(
                get_snowflake_analysis(ticker, peers), timeout=_STEP_TIMEOUT
            )
        except Exception as e:
            await wa_send_text(phone, f"❌ Erro na análise de *{ticker}*: {e}")
            await _send_main_menu(phone)
            return

        stock = yf.Ticker(ticker)
        try:
            info = stock.info
            price = _f(info.get("currentPrice") or info.get("regularMarketPrice"))
            if price is None and not (info.get("longName") or info.get("shortName")):
                await wa_send_text(
                    phone,
                    f"❌ *Ticker '{ticker}' não encontrado.*\n\n"
                    f"Verifique se o símbolo está correto.\n"
                    f"_Exemplos: AAPL, MSFT, KLAC, NVDA_",
                )
                await _send_main_menu(phone)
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
            analysts = _fetch_analysts_wa(price, info, stock)
        except Exception:
            await wa_send_text(
                phone,
                f"❌ *Não foi possível buscar dados para '{ticker}'.*\n\n"
                f"Verifique o símbolo ou tente novamente.\n"
                f"_Exemplos: AAPL, MSFT, KLAC, NVDA_",
            )
            await _send_main_menu(phone)
            return

        text = format_wa_analysis(ticker, company_name, sector, price_data, snowflake_result, analysts)
        await wa_send_text(phone, _truncate(text))
        await _send_main_menu(phone)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro inesperado: {e}")
        await _send_main_menu(phone)


# ---------------------------------------------------------------------------
# Menu builders (numbered text menus)
# ---------------------------------------------------------------------------

async def _send_main_menu(phone: str) -> None:
    _set_state(phone, state="main_menu", analysis_source="", options=[], sector="")
    text = (
        "📊 *Radar de Ativos*\n\n"
        "1. 📈 Maiores Altas\n"
        "2. 📉 Maiores Baixas\n"
        "3. 🏢 Buscar por Setor\n"
        "4. 📰 Resumo do Dia\n"
        "5. 🔍 Analisar Ação\n\n"
        "Responda com o número da opção."
    )
    await wa_send_text(phone, text)


async def _send_sectors_menu(phone: str) -> None:
    _set_state(phone, state="sectors_menu", analysis_source="", options=list(SECTOR_NAMES), sector="")
    lines = ["🏢 *Setores de Mercado*\n"]
    for i, s in enumerate(SECTOR_NAMES, 1):
        lines.append(f"{i}. {s}")
    lines.append("\n0. 🏠 Menu Principal\n\nResponda com o número do setor.")
    await wa_send_text(phone, "\n".join(lines))


async def _send_gainers(phone: str) -> None:
    _set_state(phone, analysis_source="gainers")
    await wa_send_text(phone, "⏳ Buscando maiores altas...")
    try:
        import yfinance.screener.screener as sc_mod
        data = sc_mod.screen("day_gainers", count=25)
        quotes = data.get("quotes", [])
        results = []
        for q in quotes:
            sym = q.get("symbol", "")
            price = q.get("regularMarketPrice")
            chg_pct = q.get("regularMarketChangePercent")
            if sym.endswith(("W", "U")) or "." in sym:
                continue
            if not price or float(price) < 5.0:
                continue
            results.append({
                "ticker": sym,
                "price": round(float(price), 2),
                "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
            })
            if len(results) >= 5:
                break

        if not results:
            await wa_send_text(phone, "📊 Nenhuma ação disponível no momento.")
            await _send_main_menu(phone)
            return

        tickers = [r["ticker"] for r in results]
        _set_state(phone, state="gainers_list", options=tickers)

        lines = ["📈 *Maiores Altas do Dia*\n"]
        for i, r in enumerate(results, 1):
            chg = r.get("change_pct")
            chg_str = f"+{chg:.2f}%" if chg is not None else ""
            lines.append(f"{i}. *{r['ticker']}*  ${r['price']:.2f}  {chg_str}")
        lines.append("\n0. 🏠 Menu Principal\n\nResponda com o número para analisar.")
        await wa_send_text(phone, "\n".join(lines))

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar maiores altas: {e}")
        await _send_main_menu(phone)


async def _send_losers(phone: str) -> None:
    _set_state(phone, analysis_source="losers")
    await wa_send_text(phone, "⏳ Buscando maiores baixas...")
    try:
        import yfinance.screener.screener as sc_mod
        data = sc_mod.screen("day_losers", count=25)
        quotes = data.get("quotes", [])
        results = []
        for q in quotes:
            sym = q.get("symbol", "")
            price = q.get("regularMarketPrice")
            chg_pct = q.get("regularMarketChangePercent")
            if sym.endswith(("W", "U")) or "." in sym:
                continue
            if not price or float(price) < 5.0:
                continue
            results.append({
                "ticker": sym,
                "price": round(float(price), 2),
                "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
            })
            if len(results) >= 5:
                break

        if not results:
            await wa_send_text(phone, "📊 Nenhuma ação disponível no momento.")
            await _send_main_menu(phone)
            return

        tickers = [r["ticker"] for r in results]
        _set_state(phone, state="losers_list", options=tickers)

        lines = ["📉 *Maiores Baixas do Dia*\n"]
        for i, r in enumerate(results, 1):
            chg = r.get("change_pct")
            chg_str = f"{chg:.2f}%" if chg is not None else ""
            lines.append(f"{i}. *{r['ticker']}*  ${r['price']:.2f}  {chg_str}")
        lines.append("\n0. 🏠 Menu Principal\n\nResponda com o número para analisar.")
        await wa_send_text(phone, "\n".join(lines))

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar maiores baixas: {e}")
        await _send_main_menu(phone)


async def _send_sector_stocks(phone: str, sector_name: str) -> None:
    normalized = SECTOR_NORMALIZE.get(sector_name.lower(), sector_name)
    _set_state(phone, analysis_source=f"sector:{normalized}")
    await wa_send_text(phone, f"⏳ Buscando ações do setor *{normalized}*...")
    try:
        tickers = get_fallback_peers(normalized)
        if not tickers:
            await wa_send_text(phone, f"❌ Setor '{normalized}' não encontrado.")
            await _send_sectors_menu(phone)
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
                return {
                    "ticker": sym,
                    "price": round(float(price), 2) if price else None,
                    "change_pct": chg,
                    "market_cap": float(cap) if cap else 0,
                }
            except Exception:
                return None

        raw = await asyncio.gather(*[_fetch(sym) for sym in tickers])
        valid = [r for r in raw if r and r.get("market_cap", 0) > 0]
        top = sorted(valid, key=lambda x: x["market_cap"], reverse=True)[:10]

        if not top:
            await wa_send_text(phone, "📊 Nenhuma ação disponível para este setor.")
            await _send_sectors_menu(phone)
            return

        stock_tickers = [r["ticker"] for r in top]
        _set_state(phone, state="sector_stocks", options=stock_tickers, sector=normalized)

        lines = [f"🏢 *{normalized}*\n"]
        for i, r in enumerate(top, 1):
            chg = r.get("change_pct")
            price = r.get("price")
            if price and chg is not None:
                sign = "+" if chg >= 0 else ""
                desc = f"${price:.2f}  {sign}{chg:.2f}%"
            elif price:
                desc = f"${price:.2f}"
            else:
                desc = ""
            lines.append(f"{i}. *{r['ticker']}*  {desc}")
        lines.append("\n0. 🏠 Menu Principal\n\nResponda com o número para analisar.")
        await wa_send_text(phone, "\n".join(lines))

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar setor: {e}")
        await _send_main_menu(phone)


async def _send_summary(phone: str) -> None:
    from main import _fetch_gurufocus_body, _parse_stock_news
    from services.claude_service import translate_news_items

    await wa_send_text(phone, "⏳ Buscando resumo do dia...")
    try:
        subject, body = await asyncio.to_thread(_fetch_gurufocus_body)
        news = _parse_stock_news(body)
        news = await translate_news_items(news)

        if "First Look" in subject:
            header = "*🌅 FIRST LOOK — Resumo da Manhã*"
        elif "Market Today" in subject:
            header = "*🌙 MARKET TODAY — Resumo do Dia*"
        else:
            header = "*📰 RESUMO DO DIA*"

        if not news:
            await wa_send_text(phone, "📰 Sem notícias disponíveis no momento.")
        else:
            items = [f"{i}. {item}" for i, item in enumerate(news, 1)]
            chunk_lines: list[str] = []
            for item in items:
                candidate = header + "\n\n" + "\n\n".join(chunk_lines + [item])
                if len(candidate) > 4000 and chunk_lines:
                    await wa_send_text(phone, header + "\n\n" + "\n\n".join(chunk_lines))
                    chunk_lines = [item]
                else:
                    chunk_lines.append(item)
            if chunk_lines:
                await wa_send_text(phone, header + "\n\n" + "\n\n".join(chunk_lines))

        await _send_main_menu(phone)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar resumo: {e}")
        await _send_main_menu(phone)


# ---------------------------------------------------------------------------
# Main message dispatcher
# ---------------------------------------------------------------------------

async def process_wa_message(phone: str, text: str) -> None:
    """Entry point for incoming WhatsApp messages.

    phone: bare phone number (digits only, no @c.us or +)
    text:  message body text
    """
    # Admin commands bypass the access check
    if await _wa_handle_admin(phone, text):
        return

    allowed, status = _wa_check_access(phone)
    if not allowed:
        pix_key = os.getenv("PIX_KEY", "")
        monthly = os.getenv("MONTHLY_PRICE", "9,90")
        await wa_send_text(
            phone,
            f"🔒 *Seu período de teste encerrou.*\n\n"
            f"Para continuar, assine o plano:\n\n"
            f"💰 *R$ {monthly}/mês* via Pix\n"
            f"Chave: `{pix_key}`\n\n"
            f"Após o pagamento, envie o comprovante para liberação.",
        )
        return

    state = _get_state(phone)
    current_state = state.get("state", "idle")
    text_stripped = text.strip()
    text_lower = text_stripped.lower()

    # "0", "menu" or similar always go back to main menu (except when waiting for ticker)
    if current_state != "awaiting_ticker" and text_lower in ("0", "menu", "inicio", "início", "voltar"):
        await _send_main_menu(phone)
        return

    if current_state == "awaiting_ticker":
        ticker = text_stripped.upper()
        if not ticker or len(ticker) > 10 or not re.match(r"^[A-Z0-9.\-]+$", ticker):
            await wa_send_text(phone, "⚠️ Digite um ticker válido (ex: AAPL, MSFT, NVDA) ou envie *menu* para voltar.")
            return
        _set_state(phone, state="idle")
        await _do_wa_analysis(phone, ticker)
        return

    if current_state == "main_menu":
        if text_stripped == "1":
            await _send_gainers(phone)
        elif text_stripped == "2":
            await _send_losers(phone)
        elif text_stripped == "3":
            await _send_sectors_menu(phone)
        elif text_stripped == "4":
            await _send_summary(phone)
        elif text_stripped == "5":
            _set_state(phone, state="awaiting_ticker", analysis_source="")
            await wa_send_text(phone, "🔍 *Analisar Ação*\n\nDigite o ticker da ação:\n_Exemplos: AAPL, MSFT, NVDA, KLAC_\n\nOu envie *menu* para voltar.")
        else:
            await _send_main_menu(phone)
        return

    if current_state == "sectors_menu":
        options = state.get("options", [])
        if text_stripped.isdigit():
            idx = int(text_stripped) - 1
            if 0 <= idx < len(options):
                await _send_sector_stocks(phone, options[idx])
                return
        await _send_sectors_menu(phone)
        return

    if current_state in ("gainers_list", "losers_list"):
        options = state.get("options", [])
        if text_stripped.isdigit():
            idx = int(text_stripped) - 1
            if 0 <= idx < len(options):
                await _do_wa_analysis(phone, options[idx])
                return
        if current_state == "gainers_list":
            await _send_gainers(phone)
        else:
            await _send_losers(phone)
        return

    if current_state == "sector_stocks":
        options = state.get("options", [])
        if text_stripped.isdigit():
            idx = int(text_stripped) - 1
            if 0 <= idx < len(options):
                await _do_wa_analysis(phone, options[idx])
                return
        sector = state.get("sector", "")
        if sector:
            await _send_sector_stocks(phone, sector)
        else:
            await _send_main_menu(phone)
        return

    # Default: show main menu
    await _send_main_menu(phone)
