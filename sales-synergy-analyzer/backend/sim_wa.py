"""Simula uma mensagem recebida da uazapi no servidor local.

Uso:  python sim_wa.py "oi"
      python sim_wa.py "3" --phone 5585999990000
As respostas do bot aparecem no terminal do servidor (WHATSAPP_ENV=local).
"""
import argparse
import os
import time

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("text", nargs="+")
ap.add_argument("--phone", default="5500000000000")
ap.add_argument("--url", default="http://127.0.0.1:8000/webhook/whatsapp")
args = ap.parse_args()

jid = f"{args.phone}@s.whatsapp.net"
msg_id = f"SIM{int(time.time() * 1000)}"
payload = {
    "EventType": "messages",
    "owner": "5511999999999",
    "token": os.getenv("UAZAPI_TOKEN", "teste"),
    "BaseUrl": "http://local",
    "instanceName": "local",
    "message": {
        "id": f"5511999999999:{msg_id}",
        "messageid": msg_id,
        "chatid": jid,
        "sender": jid,
        "senderName": "Teste local",
        "fromMe": False,
        "isGroup": False,
        "messageType": "Conversation",
        "text": " ".join(args.text),
        "messageTimestamp": int(time.time() * 1000),
    },
}
print("HTTP", httpx.post(args.url, json=payload, timeout=30).status_code)
