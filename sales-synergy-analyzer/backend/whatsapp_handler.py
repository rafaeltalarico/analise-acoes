"""
WhatsApp bot handler using Meta Cloud API (Interactive List Messages).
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

# Short labels for sector back buttons (WhatsApp button title max 20 chars)
SECTOR_SHORT = {
    "Financial Services": "Financials",
    "Consumer Cyclical": "Cons. Cyclical",
    "Communication Services": "Communication",
    "Consumer Defensive": "Cons. Defensive",
    "Basic Materials": "Materials",
}


def _get_state(phone: str) -> dict:
    if phone not in _WA_STATE:
        _WA_STATE[phone] = {"state": "idle", "analysis_source": ""}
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
    # Try exact match first, then 9th-digit variant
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
    ativos = trials = expirados = 0
    lines = [_wa_stats_text(), ""]
    for u in users:
        phone = u["phone"]
        trial_exp = datetime.fromisoformat(u["trial_expires"])
        sub_str = u.get("subscription_expires")
        if sub_str and datetime.fromisoformat(sub_str) > now:
            status = "✅ Ativo"
            exp_date = datetime.fromisoformat(sub_str).strftime("%d/%m/%Y")
            ativos += 1
        elif now <= trial_exp:
            status = "⏱ Trial"
            exp_date = trial_exp.strftime("%d/%m/%Y")
            trials += 1
        else:
            status = "🔒 Expirado"
            exp_date = trial_exp.strftime("%d/%m/%Y")
            expirados += 1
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
            target = parts[1].replace("+", "")
            days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
            expires = datetime.now(timezone.utc) + timedelta(days=days)
            # Resolve the phone as stored in the DB (may differ by Brazilian 9th digit)
            all_users = _wa_db_list_users()
            stored = next((u["phone"] for u in all_users if _wa_phones_match(target, u["phone"])), target)
            wa_db_set_subscription(stored, expires)
            await wa_send_text(phone, f"✅ +{stored} liberado por {days} dias (até {expires.strftime('%d/%m/%Y')}).")
        return True
    return False


# ---------------------------------------------------------------------------
# Meta Cloud API helpers
# ---------------------------------------------------------------------------

def _wa_is_dev() -> bool:
    return os.getenv("WHATSAPP_ENV", "prod").lower() == "dev"


def _wa_api_url() -> str:
    if _wa_is_dev():
        pid = os.getenv("WHATSAPP_TEST_PHONE_NUMBER_ID", "")
    else:
        pid = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    return f"https://graph.facebook.com/v20.0/{pid}/messages"


def _wa_headers() -> dict:
    if _wa_is_dev():
        token = os.getenv("WHATSAPP_TEST_ACCESS_TOKEN", "")
    else:
        token = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _br_fix(phone: str) -> str:
    """Celular BR sem o 9º dígito (55 + DDD + 8 dígitos) -> adiciona o 9."""
    if phone.startswith("55") and len(phone) == 12 and phone[4] in "6789":
        return phone[:4] + "9" + phone[4:]
    return phone

async def _wa_post(payload: dict) -> None:
    if os.getenv("WHATSAPP_ENV", "prod").lower() == "local":
        print(f"[whatsapp:LOCAL] -> {payload}", flush=True)
        return
    payload["to"] = _br_fix(payload["to"])
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(_wa_api_url(), headers=_wa_headers(), json=payload)
        if not resp.is_success:
            print(f"[whatsapp] API error {resp.status_code}: {resp.text}", flush=True)
        resp.raise_for_status()


async def wa_send_text(phone: str, text: str) -> None:
    await _wa_post({
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "text",
        "text": {"body": text[:4096]},
    })


async def wa_send_list(
    phone: str,
    body: str,
    button_label: str,
    sections: list,
    header: str = "",
) -> None:
    interactive: dict = {
        "type": "list",
        "body": {"text": body[:1024]},
        "action": {
            "button": button_label[:20],
            "sections": sections,
        },
    }
    if header:
        interactive["header"] = {"type": "text", "text": header[:60]}
    await _wa_post({
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": interactive,
    })


async def wa_send_buttons(phone: str, body: str, buttons: list) -> None:
    await _wa_post({
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {"buttons": buttons[:3]},
        },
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
    source = _get_state(phone).get("analysis_source", "")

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
            return

        text = format_wa_analysis(ticker, company_name, sector, price_data, snowflake_result, analysts)
        await wa_send_text(phone, _truncate(text))

        # Build navigation buttons based on source
        if source == "gainers":
            buttons = [
                {"type": "reply", "reply": {"id": "back:gainers", "title": "📈 Maiores Altas"}},
                {"type": "reply", "reply": {"id": "back:menu",    "title": "🏠 Menu Principal"}},
            ]
        elif source == "losers":
            buttons = [
                {"type": "reply", "reply": {"id": "back:losers", "title": "📉 Maiores Baixas"}},
                {"type": "reply", "reply": {"id": "back:menu",   "title": "🏠 Menu Principal"}},
            ]
        elif source.startswith("sector:"):
            sector_name = source.split(":", 1)[1]
            short = SECTOR_SHORT.get(sector_name, sector_name)[:14]
            sector_id = sector_name.replace(" ", "_")
            buttons = [
                {"type": "reply", "reply": {"id": f"back:sector:{sector_id}", "title": f"🔙 {short}"}},
                {"type": "reply", "reply": {"id": "back:sectors",              "title": "🏢 Setores"}},
                {"type": "reply", "reply": {"id": "back:menu",                 "title": "🏠 Menu Principal"}},
            ]
        else:
            buttons = [
                {"type": "reply", "reply": {"id": "menu:ticker", "title": "🔍 Nova Análise"}},
                {"type": "reply", "reply": {"id": "back:menu",   "title": "🏠 Menu Principal"}},
            ]

        await wa_send_buttons(phone, "O que deseja fazer agora?", buttons)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro inesperado: {e}")


# ---------------------------------------------------------------------------
# Menu builders
# ---------------------------------------------------------------------------

async def _send_main_menu(phone: str) -> None:
    _set_state(phone, state="idle", analysis_source="")
    await wa_send_list(
        phone=phone,
        header="📊 Radar de Ativos",
        body="Bem-vindo! Escolha uma opção:",
        button_label="Ver opções",
        sections=[{
            "title": "Menu Principal",
            "rows": [
                {"id": "menu:gainers",  "title": "📈 Maiores Altas",    "description": "Ações em alta no dia"},
                {"id": "menu:losers",   "title": "📉 Maiores Baixas",   "description": "Ações em queda no dia"},
                {"id": "menu:sectors",  "title": "🏢 Buscar por Setor", "description": "Explore ações por setor"},
                {"id": "menu:summary",  "title": "📰 Resumo do Dia",    "description": "Principais notícias do mercado"},
                {"id": "menu:ticker",   "title": "🔍 Analisar Ação",    "description": "Digite o ticker para analisar"},
            ],
        }],
    )


async def _send_sectors_menu(phone: str) -> None:
    _set_state(phone, analysis_source="")
    rows = [
        {"id": f"sector:{s.replace(' ', '_')}", "title": s[:24]}
        for s in SECTOR_NAMES[:9]
    ]
    rows.append({"id": "menu:sectors_page2", "title": "Ver mais setores ›"})
    await wa_send_list(
        phone=phone,
        header="🏢 Setores de Mercado",
        body="Escolha um setor para ver as principais ações:",
        button_label="Ver setores",
        sections=[
            {"title": "Setores (1-9)", "rows": rows},
        ],
    )


async def _send_sectors_menu_page2(phone: str) -> None:
    _set_state(phone, analysis_source="")
    rows = [
        {"id": f"sector:{s.replace(' ', '_')}", "title": s[:24]}
        for s in SECTOR_NAMES[9:]
    ]
    rows.append({"id": "back:menu", "title": "🏠 Menu Principal"})
    await wa_send_list(
        phone=phone,
        header="🏢 Setores de Mercado",
        body="Escolha um setor para ver as principais ações:",
        button_label="Ver setores",
        sections=[
            {"title": "Setores (10-11)", "rows": rows},
        ],
    )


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

        rows = []
        for r in results[:5]:
            chg = r.get("change_pct")
            desc = f"${r['price']:.2f}  +{chg:.2f}%" if chg is not None else f"${r['price']:.2f}"
            rows.append({
                "id": f"analyze:{r['ticker']}",
                "title": r["ticker"][:24],
                "description": desc[:72],
            })

        await wa_send_list(
            phone=phone,
            header="📈 Maiores Altas do Dia",
            body="Selecione uma ação para analisar:",
            button_label="Ver ações",
            sections=[
                {"title": "Top Altas", "rows": rows},
                {"title": "Navegação", "rows": [{"id": "back:menu", "title": "🏠 Menu Principal"}]},
            ],
        )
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

        rows = []
        for r in results[:5]:
            chg = r.get("change_pct")
            desc = f"${r['price']:.2f}  {chg:.2f}%" if chg is not None else f"${r['price']:.2f}"
            rows.append({
                "id": f"analyze:{r['ticker']}",
                "title": r["ticker"][:24],
                "description": desc[:72],
            })

        await wa_send_list(
            phone=phone,
            header="📉 Maiores Baixas do Dia",
            body="Selecione uma ação para analisar:",
            button_label="Ver ações",
            sections=[
                {"title": "Top Baixas", "rows": rows},
                {"title": "Navegação", "rows": [{"id": "back:menu", "title": "🏠 Menu Principal"}]},
            ],
        )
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

        rows = []
        for r in top:
            chg = r.get("change_pct")
            price = r.get("price")
            if price and chg is not None:
                sign = "+" if chg >= 0 else ""
                desc = f"${price:.2f}  {sign}{chg:.2f}%"
            elif price:
                desc = f"${price:.2f}"
            else:
                desc = ""
            rows.append({
                "id": f"analyze:{r['ticker']}",
                "title": r["ticker"][:24],
                "description": desc[:72],
            })

        await wa_send_list(
            phone=phone,
            header=f"🏢 {normalized}",
            body="Selecione uma ação para analisar:",
            button_label="Ver ações",
            sections=[{"title": "Principais Ações", "rows": rows}],
        )
    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar setor: {e}")
        await _send_main_menu(phone)


async def _send_summary(phone: str) -> None:
    from main import _fetch_gurufocus_body, _parse_stock_news  # lazy import avoids circular dep at module load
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

        await wa_send_buttons(
            phone,
            "O que deseja fazer?",
            [{"type": "reply", "reply": {"id": "back:menu", "title": "🏠 Menu Principal"}}],
        )
    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar resumo: {e}")
        await _send_main_menu(phone)


# ---------------------------------------------------------------------------
# Main message dispatcher
# ---------------------------------------------------------------------------

async def process_wa_message(phone: str, message: dict) -> None:
    """Entry point for incoming WhatsApp messages."""
    msg_type = message.get("type")
    state = _get_state(phone)

    # Admin commands bypass the access check so the owner can manage users
    # even when their own trial/subscription has expired.
    if msg_type == "text":
        text = message.get("text", {}).get("body", "").strip()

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

    if msg_type == "text":
        if state.get("state") == "awaiting_ticker":
            ticker = text.upper()
            if not ticker or len(ticker) > 10 or not re.match(r"^[A-Z0-9.\-]+$", ticker):
                await wa_send_text(phone, "⚠️ Digite um ticker válido (ex: AAPL, MSFT, NVDA).")
                return
            _set_state(phone, state="idle")
            await _do_wa_analysis(phone, ticker)
        else:
            await _send_main_menu(phone)

    elif msg_type == "interactive":
        interactive = message.get("interactive", {})
        itype = interactive.get("type")

        if itype == "list_reply":
            item_id = interactive.get("list_reply", {}).get("id", "")
            await _handle_list_reply(phone, item_id)
        elif itype == "button_reply":
            btn_id = interactive.get("button_reply", {}).get("id", "")
            await _handle_button_reply(phone, btn_id)
        else:
            await _send_main_menu(phone)

    else:
        await _send_main_menu(phone)


async def _handle_list_reply(phone: str, item_id: str) -> None:
    if item_id == "menu:gainers":
        await _send_gainers(phone)

    elif item_id == "menu:losers":
        await _send_losers(phone)

    elif item_id == "menu:sectors":
        await _send_sectors_menu(phone)

    elif item_id == "menu:sectors_page2":
        await _send_sectors_menu_page2(phone)

    elif item_id == "menu:summary":
        await _send_summary(phone)

    elif item_id == "menu:ticker":
        _set_state(phone, state="awaiting_ticker", analysis_source="")
        await wa_send_text(
            phone,
            "🔍 *Analisar Ação*\n\nDigite o ticker da ação:\n_Exemplos: AAPL, MSFT, NVDA, KLAC_",
        )

    elif item_id.startswith("sector:"):
        sector_name = item_id.split(":", 1)[1].replace("_", " ")
        await _send_sector_stocks(phone, sector_name)

    elif item_id.startswith("analyze:"):
        ticker = item_id.split(":", 1)[1].upper()
        await _do_wa_analysis(phone, ticker)

    else:
        await _send_main_menu(phone)


async def _handle_button_reply(phone: str, btn_id: str) -> None:
    if btn_id == "back:menu":
        await _send_main_menu(phone)

    elif btn_id == "back:gainers":
        await _send_gainers(phone)

    elif btn_id == "back:losers":
        await _send_losers(phone)

    elif btn_id == "back:sectors":
        await _send_sectors_menu(phone)

    elif btn_id.startswith("back:sector:"):
        sector_name = btn_id.split(":", 2)[2].replace("_", " ")
        await _send_sector_stocks(phone, sector_name)

    elif btn_id == "menu:ticker":
        _set_state(phone, state="awaiting_ticker", analysis_source="")
        await wa_send_text(
            phone,
            "🔍 *Analisar Ação*\n\nDigite o ticker da ação:\n_Exemplos: AAPL, MSFT, NVDA, KLAC_",
        )

    else:
        await _send_main_menu(phone)
