# Notas do projeto — Radar de Ativos

Última atualização: 02/12/2026

## Servidor e acesso

- Servidor: `169.58.200.239` (Contabo, Ubuntu 24.04), usuário `root`
- Conectar, a partir do PowerShell do seu computador: `ssh root@169.58.200.239`
- Projeto no servidor: `/opt/analise-acoes`
- Comando do Docker: `docker compose` (com espaço). O `docker-compose` v1 não existe.
- Domínio: `radar-ativos.duckdns.org` (certificados em `/etc/letsencrypt/live/radar-ativos.duckdns.org/`)
- Repositório: `rafaeltalarico/analise-acoes`

## Branches

| Branch | Uso |
|---|---|
| `versao_prod_telegram` | **Produção atual no servidor.** Bot e canal do Telegram. Sem código de WhatsApp. |
| `versao_whatsapp` | Bot do WhatsApp pela API oficial da Meta. Parou de funcionar (webhook da Meta desconfigurado). |
| `versao_whatsapp_uazapi` | WhatsApp pela **uazapi** (código pronto e testado, falta implantar e conectar). Inclui também todo o código do Telegram, com as correções da produção. |

Cada branch tem um `docker-compose.yml` diferente. Trocar de branch no servidor muda quais containers existem.

## Estado atual (23/11/2026)

- Servidor na branch `versao_prod_telegram`, commit `b7af30d`.
- Telegram funcionando: bot privado e canal `t.me/radar_de_ativosEUA`.
- Mensagens do bot e do canal agora podem ser copiadas (testado, funcionou).
- Acesso do dono liberado por 60 dias com `/liberar 8853933598 60 0` (ID do dono: `OWNER_CHAT_ID=8853933598`).
- Jobs do canal (horário de Brasília): 10h30 (First Look), 12h00 (movers), 20h30 (Market Today). Não rodam em fins de semana nem feriados nacionais.
- O grupo do WhatsApp está sendo alimentado manualmente, copiando as mensagens do Telegram.

## Alteração local fora do git (importante)

`nginx/nginx.conf` no servidor foi editado à mão: o texto `SEU_DOMINIO` foi trocado por `radar-ativos.duckdns.org`. O repositório guarda a versão genérica. Um `git checkout`, `git reset --hard` ou troca de branch sem `git stash` apaga a correção e derruba o nginx.

Para refazer:
```bash
cd /opt/analise-acoes
sed -i 's/SEU_DOMINIO/radar-ativos.duckdns.org/g' nginx/nginx.conf
docker compose restart nginx
```

Para atualizar o código sem perder a correção:
```bash
git stash && git pull origin versao_prod_telegram && git stash pop
docker compose up -d --build
```

## Erros encontrados e correções

1. **Canal sem o resumo do dia (horário de verão dos EUA):** o job rodava antes do email do GuruFocus chegar. Corrigido: jobs às 10h30 e 20h30 BRT (13:30 e 23:30 UTC).
2. **Postagens em fim de semana e feriado:** adicionado filtro `_is_market_day()` com a biblioteca `holidays`.
3. **`ModuleNotFoundError: holidays`:** o pacote tinha sido adicionado ao `requirements.txt` da raiz, mas o Docker usa `sales-synergy-analyzer/requirements.txt`. Corrigido no arquivo certo.
4. **`holidays.Brazil(state="BR")`:** "BR" é código de país, não de estado. Correto: `holidays.Brazil()`.
5. **"Message is too long" no canal:** itens acima de 500 caracteres agora são truncados e o limite de cada mensagem desconta o texto de rodapé (`_CHANNEL_CTA`). Corrigido na `versao_prod_telegram`. Ainda não foi aplicado na `versao_whatsapp`.
6. **WhatsApp: comandos de admin bloqueados por falta de assinatura:** a checagem de acesso rodava antes dos comandos de admin. Agora os comandos de admin vêm primeiro.
7. **WhatsApp: `/liberar` não funcionava (9º dígito):** o webhook do WhatsApp omite o 9º dígito dos celulares brasileiros (`5585 9XXXXXXX` chega como `5585 XXXXXXX`). Agora o `/liberar` e a checagem de acesso comparam as duas formas com `_wa_phones_match`.
8. **WhatsApp parou de responder:** o servidor tinha sido colocado na `versao_prod_telegram`, que não tem o webhook do WhatsApp. A Meta recebeu 404 e suspendeu as entregas. Depois, mesmo na branch certa, o webhook da Meta ficou desconfigurado.
9. **WAHA abandonado:** a porta 3000 estava ocupada por um `ssh -L` aberto dentro do próprio servidor, e as credenciais do WAHA mudavam a cada reinício porque `WAHA_API_KEY` estava vazia no `.env`. Decisão: usar a uazapi.
10. **Telegram em produção parou (causa dupla):**
    - O `nginx.conf` do servidor voltou ao texto `SEU_DOMINIO` (consequência de `git reset --hard`/checkout), então o nginx entrava em loop de reinício.
    - O certificado Let's Encrypt venceu em 16/11/2026 (`certificate has expired`). A renovação automática falhava porque o certbot usa o modo `standalone` (precisa da porta 80) e o nginx ocupava a porta.
    - Correção: renovação manual com `--pre-hook` (para o nginx) e `--post-hook` (liga o nginx). Os hooks ficaram salvos na configuração de renovação. Novo vencimento: 21/02/2027.
11. **Cópia de mensagens bloqueada no Telegram:** o bot usava `Defaults(protect_content=True)`. Agora é `False`, e as postagens do canal também saem sem proteção. Mensagens antigas continuam protegidas, porque a proteção é gravada no momento do envio.

## Pendências

1. **Implantar a uazapi no servidor** (código pronto na `versao_whatsapp_uazapi`):
   - Passos no servidor (`root@169.58.200.239`, pasta `/opt/analise-acoes`):
     1. `git stash && git checkout versao_whatsapp_uazapi && git pull origin versao_whatsapp_uazapi && git stash pop` (o `stash` preserva o domínio no `nginx.conf`).
     2. Acrescentar ao `.env` (o token fica só no servidor, nunca no chat): `UAZAPI_URL=https://free.uazapi.com`, `UAZAPI_TOKEN=...` (token da instância), `WHATSAPP_OWNER_PHONE=5585...` (dono, só dígitos). Modelo em `.env.example`.
     3. `docker compose up -d --build --remove-orphans` (remove o container `waha` que sobrou). Nos logs deve aparecer `[whatsapp] Webhook configurado: https://radar-ativos.duckdns.org/webhook/whatsapp`.
     4. Mandar `/grupos` para o número do bot, a partir do número do dono: o bot lista os grupos com o JID (termina em `@g.us`). Copiar o do grupo para `WHATSAPP_GROUP_ID` no `.env` e rodar `docker compose up -d`.
   - Como funciona agora: conversa individual com menus numerados (1 a 5, 0 volta); o grupo recebe as mesmas postagens do canal do Telegram (10h30, 12h00 e 20h30 BRT, sem fins de semana e feriados). O envio vai para `{UAZAPI_URL}/send/text` com o header `token`; a mensagem recebida chega em `/webhook/whatsapp` (evento `messages`).
   - O webhook é registrado sozinho na subida do container (`POST /webhook`, ignora mensagens da própria API, da própria conta e de grupos). O token do payload é conferido contra `UAZAPI_TOKEN`.
   - A documentação da uazapi só é acessível se `docs.uazapi.com` e `free.uazapi.com` estiverem liberados na rede do ambiente (já liberados). Texto completo em `https://docs.uazapi.com/llms-full.txt`.
   - Em dúvida: o grupo hoje só recebe as postagens agendadas. Responder a comandos dentro do grupo não foi implementado.
   - Risco a lembrar: a uazapi usa o protocolo não oficial do WhatsApp Web, então existe risco de banimento do número. Por isso o número foi "esquentado" e as postagens do grupo saem com 1,5 s de intervalo.
   - O serviço `waha` e as variáveis `WAHA_*` foram removidos do código; apagar as linhas `WAHA_*` do `.env` do servidor.
2. ~~Aplicar a correção de "Message is too long" na `versao_whatsapp_uazapi`~~ (feito em 02/12/2026, junto com a liberação de cópia).
3. Decidir se o domínio real entra no repositório (`nginx.conf`) para não depender do `sed` manual.
4. Conferir em cerca de 60 dias se a renovação automática do certificado funcionou (`certbot renew --dry-run`).

## Regras de trabalho combinadas

- Sempre informar o endereço do servidor (`169.58.200.239`) quando um comando for para o servidor.
- Conferir a branch correta antes de editar (produção do Telegram = `versao_prod_telegram`).
- Não presumir: se faltar informação (tela, documentação, formato de API), perguntar ou pedir o trecho.
