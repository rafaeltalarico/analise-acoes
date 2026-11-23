# Notas do projeto — Radar de Ativos

Última atualização: 23/11/2026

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
| `versao_whatsapp_uazapi` | Migração do WhatsApp. Hoje tem o código do WAHA, que foi abandonado. Vai receber a uazapi. |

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

1. **Integração com a uazapi** (próxima tarefa):
   - Servidor da uazapi: `https://free.uazapi.com`
   - Documentação: `https://docs.uazapi.com/`
   - O ambiente de desenvolvimento não resolve esses domínios, então eu não consigo ler a documentação. Duas saídas: liberar `docs.uazapi.com` e `free.uazapi.com` nas configurações de rede do ambiente, ou colar da documentação (1) o endpoint e o JSON de enviar texto com o header do token, (2) como configurar o webhook, (3) um exemplo do JSON de mensagem recebida.
   - Perguntas em aberto: a instância já foi criada e o número conectado? O servidor "free" tem limite ou expiração? A uazapi usa o protocolo não oficial do WhatsApp Web (risco de banimento do número)?
   - Não colar o token da instância no chat. Ele vai no `.env` do servidor.
   - O que muda no código: só a camada de envio (`wa_send_text` em `whatsapp_handler.py`) e o webhook em `main.py` (`/webhook/whatsapp`). Os menus numerados, o controle de acesso e as análises não dependem da API.
   - Remover o serviço `waha` do `docker-compose.yml` da `versao_whatsapp_uazapi` e as variáveis `WAHA_*` do `.env` do servidor.
   - Estado do código na branch: `whatsapp_handler.py` já tem menus numerados em texto (sem listas interativas) e `process_wa_message(phone, text)`. As chamadas ao WAHA (`/api/sendText`, header `X-Api-Key`, `chatId` com `@c.us`) são o que será trocado.
2. Aplicar a correção de "Message is too long" na `versao_whatsapp`/`versao_whatsapp_uazapi` (hoje só existe na `versao_prod_telegram`).
3. Decidir se o domínio real entra no repositório (`nginx.conf`) para não depender do `sed` manual.
4. Conferir em cerca de 60 dias se a renovação automática do certificado funcionou (`certbot renew --dry-run`).

## Regras de trabalho combinadas

- Sempre informar o endereço do servidor (`169.58.200.239`) quando um comando for para o servidor.
- Conferir a branch correta antes de editar (produção do Telegram = `versao_prod_telegram`).
- Não presumir: se faltar informação (tela, documentação, formato de API), perguntar ou pedir o trecho.
