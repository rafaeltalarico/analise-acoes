import sys, httpx

URL = "http://127.0.0.1:8000/webhook/whatsapp"
PHONE = "5500000000000"  # número fictício

def send(message: dict):
    payload = {"object": "whatsapp_business_account", "entry": [
        {"changes": [{"value": {"messages": [{"from": PHONE, **message}]}}]}]}
    print(httpx.post(URL, json=payload).status_code)

kind, arg = sys.argv[1], " ".join(sys.argv[2:])
if kind == "text":
    send({"type": "text", "text": {"body": arg}})
elif kind == "list":
    send({"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": arg}}})
elif kind == "button":
    send({"type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": arg}}})