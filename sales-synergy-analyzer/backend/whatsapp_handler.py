"""
WhatsApp bot handler using uazapi (https://docs.uazapi.com).
"""
import asyncio
import os
import re
import sqlite3
import unicodedata
from collections import OrderedDict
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
        _WA_STATE[phone] = {"state": "idle", "analysis_source": "", "options": [], "sector": "", "jid": ""}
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
    con.execute("""
        CREATE TABLE IF NOT EXISTS wa_silenced (
            phone TEXT PRIMARY KEY,
            until TEXT NOT NULL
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
            return True, "new"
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


# ---------------------------------------------------------------------------
# Campanha: mensagens com palavras-chave são atendidas por humano, não pelo bot
# ---------------------------------------------------------------------------

_DEFAULT_SILENCE_KEYWORDS = "criterios,travei,cambio,dividendos,plano,mais informacoes sobre isso"
_DEFAULT_SILENCE_DAYS = 7


def _norm(text: str) -> str:
    """Minúsculas e sem acentos (CRITÉRIOS -> criterios)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _silence_keywords() -> list[str]:
    raw = os.getenv("WHATSAPP_SILENCE_KEYWORDS", _DEFAULT_SILENCE_KEYWORDS)
    return [k for k in (_norm(x).strip() for x in raw.split(",")) if k]


def _silence_days() -> int:
    try:
        return max(1, int(os.getenv("WHATSAPP_SILENCE_DAYS", _DEFAULT_SILENCE_DAYS)))
    except ValueError:
        return _DEFAULT_SILENCE_DAYS


def _is_campaign_message(text: str) -> bool:
    normalized = _norm(text)
    return any(k in normalized for k in _silence_keywords())


def _wa_silence(phone: str, days: int) -> None:
    until = datetime.now(timezone.utc) + timedelta(days=days)
    try:
        con = sqlite3.connect(_DB_FILE)
        con.execute("INSERT OR REPLACE INTO wa_silenced (phone, until) VALUES (?, ?)", (phone, until.isoformat()))
        con.commit()
        con.close()
    except Exception as e:
        print(f"[whatsapp] Erro ao silenciar contato: {e}", flush=True)


def _wa_is_silenced(phone: str) -> bool:
    try:
        con = sqlite3.connect(_DB_FILE)
        rows = con.execute("SELECT phone, until FROM wa_silenced").fetchall()
        con.close()
    except Exception:
        return False
    now = datetime.now(timezone.utc)
    return any(
        datetime.fromisoformat(until) > now and _wa_phones_match(phone, silenced)
        for silenced, until in rows
    )


def _wa_unsilence(phone: str) -> int:
    try:
        con = sqlite3.connect(_DB_FILE)
        rows = con.execute("SELECT phone FROM wa_silenced").fetchall()
        targets = [r[0] for r in rows if _wa_phones_match(phone, r[0])]
        for target in targets:
            con.execute("DELETE FROM wa_silenced WHERE phone = ?", (target,))
        con.commit()
        con.close()
        return len(targets)
    except Exception:
        return 0


def _wa_is_known_user(phone: str) -> bool:
    return any(_wa_phones_match(phone, u["phone"]) for u in _wa_db_list_users())


def _wa_is_owner(phone: str) -> bool:
    owner = os.getenv("WHATSAPP_OWNER_PHONE", "")
    return bool(owner) and _wa_phones_match(phone, owner)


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
    if cmd in ("/grupos", "grupos"):
        await _wa_list_groups(phone)
        return True
    if cmd.startswith("/silenciar ") or cmd.startswith("silenciar "):
        parts = text.strip().split()
        if len(parts) >= 2:
            target = re.sub(r"\D", "", parts[1])
            days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else _silence_days()
            if target:
                _wa_silence(target, days)
                await wa_send_text(phone, f"🔇 Bot em silêncio para +{target} por {days} dia(s). Para voltar: /reativar {target}")
        return True
    if cmd.startswith("/reativar ") or cmd.startswith("reativar "):
        parts = text.strip().split()
        if len(parts) >= 2:
            target = re.sub(r"\D", "", parts[1])
            n = _wa_unsilence(target) if target else 0
            await wa_send_text(phone, f"✅ Bot reativado para +{target}." if n else f"Nenhum silêncio ativo para +{target}.")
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
# uazapi helpers
# ---------------------------------------------------------------------------

_SEEN_MESSAGE_IDS: "OrderedDict[str, None]" = OrderedDict()
_SEEN_MAX = 1000
_GROUP_SEND_DELAY = 1.5


def _uaz_url() -> str:
    return os.getenv("UAZAPI_URL", "").rstrip("/")


def _uaz_token() -> str:
    return os.getenv("UAZAPI_TOKEN", "")


def _is_local() -> bool:
    return os.getenv("WHATSAPP_ENV", "prod").lower() == "local"


async def _uaz_post(endpoint: str, payload: dict) -> dict:
    if _is_local():
        if endpoint == "/send/text":
            print(f"\n[whatsapp:LOCAL] bot -> {payload['number']}\n{payload['text']}\n", flush=True)
        else:
            print(f"[whatsapp:LOCAL] {endpoint} -> {payload}", flush=True)
        return {}
    url = f"{_uaz_url()}{endpoint}"
    headers = {"Content-Type": "application/json", "token": _uaz_token()}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if not resp.is_success:
            print(f"[whatsapp] uazapi {endpoint} erro {resp.status_code}: {resp.text[:300]}", flush=True)
        resp.raise_for_status()
        try:
            return resp.json()
        except Exception:
            return {}


def _target(phone: str) -> str:
    """JID salvo do chat (valor opaco, conforme a doc da uazapi) ou o próprio identificador."""
    if "@" in phone:
        return phone
    return _WA_STATE.get(phone, {}).get("jid") or phone


async def wa_send_text(phone: str, text: str) -> None:
    await _uaz_post("/send/text", {"number": _target(phone), "text": text[:4096], "linkPreview": False})


def _jid_digits(jid: str) -> str:
    return jid.split("@")[0].split(":")[0].replace("+", "").strip()


def parse_uazapi_message(data: dict) -> Optional[dict]:
    """Extrai {phone, jid, text} de um evento 'messages' da uazapi, ou None se deve ser ignorado."""
    if not isinstance(data, dict) or data.get("EventType") != "messages":
        return None
    msg = data.get("message")
    if not isinstance(msg, dict):
        return None
    if msg.get("fromMe") or msg.get("wasSentByApi"):
        return None
    chatid = msg.get("chatid") or ""
    if not chatid or msg.get("isGroup") or chatid.endswith("@g.us"):
        return None
    text = msg.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    msg_id = str(msg.get("messageid") or msg.get("id") or "")
    if msg_id:
        if msg_id in _SEEN_MESSAGE_IDS:
            return None
        _SEEN_MESSAGE_IDS[msg_id] = None
        while len(_SEEN_MESSAGE_IDS) > _SEEN_MAX:
            _SEEN_MESSAGE_IDS.popitem(last=False)
    sender_pn = msg.get("sender_pn")
    phone = _jid_digits(sender_pn if isinstance(sender_pn, str) and sender_pn else chatid)
    if not phone:
        return None
    return {"phone": phone, "jid": chatid, "text": text}


async def wa_configure_webhook() -> None:
    """Registra na uazapi o webhook de mensagens recebidas (idempotente)."""
    base, token = _uaz_url(), _uaz_token()
    hook = os.getenv("WHATSAPP_WEBHOOK_URL", "").strip()
    if not hook:
        tg = os.getenv("TELEGRAM_WEBHOOK_URL", "").rstrip("/")
        hook = f"{tg}/webhook/whatsapp" if tg else ""
    if _is_local():
        print("[whatsapp] Modo local (WHATSAPP_ENV=local): respostas aparecem aqui, nada é enviado à uazapi.", flush=True)
        return
    if not (base and token and hook):
        print("[whatsapp] uazapi não configurada (UAZAPI_URL/UAZAPI_TOKEN) — WhatsApp desativado.", flush=True)
        return
    try:
        await _uaz_post("/webhook", {
            "enabled": True,
            "url": hook,
            "events": ["messages"],
            "excludeMessages": ["wasSentByApi", "fromMeYes", "isGroupYes"],
        })
        print(f"[whatsapp] Webhook configurado: {hook}", flush=True)
    except Exception as e:
        print(f"[whatsapp] Falha ao configurar webhook: {e}", flush=True)


# ---------------------------------------------------------------------------
# Grupo do WhatsApp — postagens agendadas
# ---------------------------------------------------------------------------

def _wa_group() -> str:
    return os.getenv("WHATSAPP_GROUP_ID", "").strip()


def _group_cta() -> str:
    cta = os.getenv("WHATSAPP_GROUP_CTA", "").strip()
    return f"\n\n{cta}" if cta else ""


async def wa_post_movers() -> None:
    group = _wa_group()
    if not group:
        return
    from main import _yf_screen_movers  # lazy import avoids circular dep at module load
    gainers, losers = await asyncio.gather(
        asyncio.to_thread(_yf_screen_movers, "gainers", 5),
        asyncio.to_thread(_yf_screen_movers, "losers", 5),
    )
    lines = ["🔥 *MAIORES ALTAS DO DIA*", ""]
    for r in gainers or []:
        pct = r.get("change_pct") or 0
        sign = "+" if pct >= 0 else ""
        lines.append(f"*{r['ticker']}*  ${r['price']:.2f}  {sign}{pct:.2f}%")
    lines += ["", "📉 *MAIORES BAIXAS DO DIA*", ""]
    for r in losers or []:
        pct = r.get("change_pct") or 0
        sign = "+" if pct >= 0 else ""
        lines.append(f"*{r['ticker']}*  ${r['price']:.2f}  {sign}{pct:.2f}%")
    await wa_send_text(group, "\n".join(lines) + _group_cta())


def _wa_news_chunks(header: str, news: list[str], suffix: str = "", limit: int = 4000) -> list[str]:
    items = [f"{i}. {item}" for i, item in enumerate(news, 1)]
    limit -= len(suffix)
    chunks: list[str] = []
    current: list[str] = []
    for item in items:
        candidate = header + "\n\n" + "\n\n".join(current + [item])
        if len(candidate) > limit and current:
            chunks.append(header + "\n\n" + "\n\n".join(current))
            current = [item]
        else:
            current.append(item)
    if current:
        chunks.append(header + "\n\n" + "\n\n".join(current) + suffix)
    return chunks


def _wa_news_header(subject: str) -> str:
    if "First Look" in subject:
        return "*🌅 FIRST LOOK — Resumo da Manhã*"
    if "Market Today" in subject:
        return "*🌙 MARKET TODAY — Resumo do Dia*"
    return "*📰 RESUMO DO DIA*"


async def wa_post_news(expected_keyword: str) -> None:
    group = _wa_group()
    if not group:
        return
    from main import _get_translated_news  # lazy import avoids circular dep at module load
    subject, news = await _get_translated_news(expected_keyword)
    if not news:
        return
    chunks = _wa_news_chunks(_wa_news_header(subject), news, suffix=_group_cta())
    for i, chunk in enumerate(chunks):
        if i:
            await asyncio.sleep(_GROUP_SEND_DELAY)
        await wa_send_text(group, chunk)


async def _wa_list_groups(phone: str) -> None:
    try:
        data = await _uaz_post("/group/list", {"limit": 50, "offset": 0, "noParticipants": True})
        groups = data.get("groups") or []
        if not groups:
            await wa_send_text(phone, "Nenhum grupo encontrado nesta instância.")
            return
        lines = [f"👥 *Grupos ({len(groups)})*\n"]
        for g in groups:
            lines.append(f"{g.get('Name') or '(sem nome)'}\n`{g.get('JID')}`")
        lines.append("\nCopie o código do grupo para WHATSAPP_GROUP_ID no .env.")
        await wa_send_text(phone, "\n".join(lines))
    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao listar grupos: {e}")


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

def _format_earnings_wa(earnings: list) -> str:
    if not earnings:
        return ""
    from main import _fmt_rev  # lazy import avoids circular dep at module load

    has_rev = any(e.get("rev_actual") is not None for e in earnings)
    parts = ["", "*📊 RESULTADOS TRIMESTRAIS*"]
    for e in earnings:
        lpa_act = e.get("lpa_actual")
        if lpa_act is None:
            continue

        lpa_est = e.get("lpa_estimate")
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
            rev_act = e.get("rev_actual")
            rev_est = e.get("rev_estimate")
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
        parts.append(f"*{e.get('date', '')}*")
        parts.append(f"```{block}```")
    return "\n".join(parts)


def format_wa_analysis(
    ticker: str,
    company_name: str,
    sector: str,
    price_data: dict,
    snowflake: dict,
    analysts: dict,
    earnings: Optional[list] = None,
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

    section = _format_earnings_wa(earnings) if earnings else ""
    if section:
        lines.append(section)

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
            await _send_after_analysis(phone)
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
                    f"_Exemplos: AAPL, GOOGL, MSFT_",
                )
                await _send_after_analysis(phone)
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
                f"_Exemplos: AAPL, GOOGL, MSFT_",
            )
            await _send_after_analysis(phone)
            return

        try:
            from main import _fetch_earnings_history  # lazy import avoids circular dep at module load
            earnings = await asyncio.to_thread(_fetch_earnings_history, stock)
        except Exception as e:
            print(f"[whatsapp] Erro ao buscar resultados trimestrais de {ticker}: {e}", flush=True)
            earnings = []

        text = format_wa_analysis(ticker, company_name, sector, price_data, snowflake_result, analysts, earnings)
        await wa_send_text(phone, _truncate(text))
        await _send_after_analysis(phone)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro inesperado: {e}")
        await _send_after_analysis(phone)


# ---------------------------------------------------------------------------
# Menu builders (numbered text menus)
# ---------------------------------------------------------------------------

_ASK_TICKER_TEXT = (
    "🔍 *Analisar Ação*\n\nDigite o ticker da ação:\n"
    "_Exemplos: AAPL, GOOGL, MSFT_\n\nOu digite *0* para voltar."
)
_LIST_LABELS = {"gainers_list": "Maiores Altas", "losers_list": "Maiores Baixas"}


def _can_go_back(state: dict) -> bool:
    return bool(state.get("list_state") and state.get("menu_text"))


def _after_analysis_text(phone: str) -> str:
    st = _get_state(phone)
    if _can_go_back(st):
        back = st["list_state"]
        label = f"o setor {st.get('sector')}" if back == "sector_stocks" else _LIST_LABELS.get(back, "a lista")
        first = f"1. 🔙 Voltar para {label}"
    else:
        first = "1. 🔍 Analisar outra ação"
    return f"O que deseja fazer agora?\n\n{first}\n0. 🏠 Menu Principal\n\nResponda com o número da opção."


async def _send_after_analysis(phone: str) -> None:
    _set_state(phone, state="after_analysis")
    await wa_send_text(phone, _after_analysis_text(phone))


async def _send_welcome(phone: str) -> None:
    await _send_main_menu(
        phone,
        intro=(
            "👋 *Bem-vindo ao Radar de Ativos!*\n\n"
            f"Seu período de teste gratuito de *{_TRIAL_DAYS} dias* começou agora.\n\n"
        ),
    )


async def _send_main_menu(phone: str, intro: str = "") -> None:
    _set_state(phone, state="main_menu", analysis_source="", options=[], sector="")
    text = intro + (
        "📊 *Radar de Ativos*\n\n"
        "1. 🔍 Analisar Ação\n"
        "2. 🏢 Buscar por Setor\n"
        "3. 📈 Maiores Altas\n"
        "4. 📉 Maiores Baixas\n"
        "5. 📰 Resumo do Dia\n\n"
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
        menu_text = "\n".join(lines)
        _set_state(phone, menu_text=menu_text)
        await wa_send_text(phone, menu_text)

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
        menu_text = "\n".join(lines)
        _set_state(phone, menu_text=menu_text)
        await wa_send_text(phone, menu_text)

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
        menu_text = "\n".join(lines)
        _set_state(phone, menu_text=menu_text)
        await wa_send_text(phone, menu_text)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar setor: {e}")
        await _send_main_menu(phone)


async def _send_summary(phone: str) -> None:
    from main import _get_translated_news  # lazy import avoids circular dep at module load

    await wa_send_text(phone, "⏳ Buscando resumo do dia...")
    try:
        subject, news = await _get_translated_news("")

        if not news:
            await wa_send_text(phone, "📰 Sem notícias disponíveis no momento.")
        else:
            for chunk in _wa_news_chunks(_wa_news_header(subject), news):
                await wa_send_text(phone, chunk)

        await _send_main_menu(phone)

    except Exception as e:
        await wa_send_text(phone, f"❌ Erro ao buscar resumo: {e}")
        await _send_main_menu(phone)


# ---------------------------------------------------------------------------
# Main message dispatcher
# ---------------------------------------------------------------------------

async def process_wa_message(phone: str, text: str, jid: str = "") -> None:
    """Entry point for incoming WhatsApp messages (conversa individual).

    phone: only digits of the sender
    text:  message body text
    jid:   chat JID to reply to (opaque value from the uazapi payload)
    """
    if jid:
        _set_state(phone, jid=jid)
    try:
        await _process_wa_message(phone, text)
    except Exception as e:
        print(f"[whatsapp] Erro ao processar mensagem de {phone}: {e}", flush=True)


def _choice(text: str, total: int) -> Optional[int]:
    """Índice (base 0) se o texto for um número de 1 a total; senão None."""
    if re.fullmatch(r"[0-9]{1,3}", text) and 1 <= int(text) <= total:
        return int(text) - 1
    return None


async def _warn_invalid(phone: str, total: int) -> None:
    await wa_send_text(
        phone,
        f"⚠️ Opção inválida. Responda com um número de 1 a {total} ou envie *0* para o menu principal.",
    )


async def _process_wa_message(phone: str, text: str) -> None:
    # Admin commands bypass the access check
    if await _wa_handle_admin(phone, text):
        return

    # Campanha: o contato é atendido por humano. O bot não responde, não cadastra e não inicia o teste
    # (usuários que já usam o bot não são afetados, exceto o dono, para poder testar).
    if _is_campaign_message(text) and (_wa_is_owner(phone) or not _wa_is_known_user(phone)):
        days = _silence_days()
        _wa_silence(phone, days)
        print(f"[whatsapp] Mensagem de campanha (contato final {phone[-4:]}): bot em silêncio por {days} dia(s).", flush=True)
        return
    if _wa_is_silenced(phone):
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

    if status == "new":
        await _send_welcome(phone)
        return

    state = _get_state(phone)
    current_state = state.get("state", "idle")
    text_stripped = text.strip()
    text_lower = text_stripped.lower()

    # "0", "menu" or similar always go back to main menu
    if text_lower in ("0", "menu", "inicio", "início", "voltar"):
        await _send_main_menu(phone)
        return

    if current_state == "awaiting_ticker":
        ticker = text_stripped.upper()
        if not ticker or len(ticker) > 10 or not re.match(r"^[A-Z0-9.\-]+$", ticker):
            await wa_send_text(phone, "⚠️ Digite um ticker válido (ex: AAPL, GOOGL, MSFT) ou digite *0* para voltar.")
            return
        _set_state(phone, state="idle", list_state="")
        await _do_wa_analysis(phone, ticker)
        return

    if current_state == "after_analysis":
        if text_stripped == "1":
            if _can_go_back(state):
                _set_state(phone, state=state["list_state"])
                await wa_send_text(phone, state["menu_text"])
            else:
                _set_state(phone, state="awaiting_ticker", analysis_source="")
                await wa_send_text(phone, _ASK_TICKER_TEXT)
            return
        await wa_send_text(phone, "⚠️ Opção inválida. Responda com *1* ou *0* para o menu principal.")
        await wa_send_text(phone, _after_analysis_text(phone))
        return

    if current_state == "main_menu":
        if text_stripped == "1":
            _set_state(phone, state="awaiting_ticker", analysis_source="")
            await wa_send_text(phone, _ASK_TICKER_TEXT)
        elif text_stripped == "2":
            await _send_sectors_menu(phone)
        elif text_stripped == "3":
            await _send_gainers(phone)
        elif text_stripped == "4":
            await _send_losers(phone)
        elif text_stripped == "5":
            await _send_summary(phone)
        else:
            await wa_send_text(phone, "⚠️ Opção inválida. Responda com um número de 1 a 5.")
            await _send_main_menu(phone)
        return

    if current_state == "sectors_menu":
        options = state.get("options", [])
        idx = _choice(text_stripped, len(options))
        if idx is not None:
            await _send_sector_stocks(phone, options[idx])
            return
        await _warn_invalid(phone, len(options))
        await _send_sectors_menu(phone)
        return

    if current_state in ("gainers_list", "losers_list", "sector_stocks"):
        options = state.get("options", [])
        idx = _choice(text_stripped, len(options))
        if idx is not None:
            _set_state(phone, list_state=current_state)
            await _do_wa_analysis(phone, options[idx])
            return
        await _warn_invalid(phone, len(options))
        menu_text = state.get("menu_text")
        if menu_text:
            await wa_send_text(phone, menu_text)
        else:
            await _send_main_menu(phone)
        return

    # Default: show main menu
    await _send_main_menu(phone)
