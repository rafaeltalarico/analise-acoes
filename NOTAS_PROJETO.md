# Notas do projeto — Radar de Ativos

Última atualização: 02/12/2026

## Servidor e acesso

- Servidor: `169.58.200.239` (Contabo, Ubuntu 24.04), usuário `root`
- Conectar, a partir do PowerShell do seu computador: `ssh root@169.58.200.239`
- Projeto no servidor: `/opt/analise-acoes`
- Comando do Docker: `docker compose` (com espaço). O `docker-compose` v1 não existe.
- Domínio do bot: `radar-ativos.duckdns.org` (certificados em `/etc/letsencrypt/live/radar-ativos.duckdns.org/`)
- Repositório: `rafaeltalarico/analise-acoes`
- uazapi: servidor `https://radardeativos.uazapi.com`, instância `radar-de-ativos` (WhatsApp Business do bot, número com final `0892`). Documentação: `https://docs.uazapi.com/` (texto completo em `/llms-full.txt`).
- Dono do bot no WhatsApp: seu número pessoal (final `9482`), em `WHATSAPP_OWNER_PHONE`. Dono no Telegram: `OWNER_CHAT_ID=8853933598`.
- Grupo do WhatsApp: `Radar de Ativos`, criado pelo número do bot (o bot é administrador).

## Branches

| Branch | Uso |
|---|---|
| `versao_whatsapp_uazapi` | **Produção atual no servidor.** WhatsApp pela uazapi e também todo o Telegram (bot e canal), com as correções da antiga produção. |
| `versao_prod_telegram` | Produção anterior (só Telegram). Fica como cópia; o Telegram dela está igual ao da `versao_whatsapp_uazapi`. |
| `versao_whatsapp` | WhatsApp pela API oficial da Meta. Abandonada. |

Cada branch tem um `docker-compose.yml` diferente. Trocar de branch no servidor muda quais containers existem.

## Estado atual (02/12/2026)

- Servidor na `versao_whatsapp_uazapi`. Containers: `api` e `nginx`. O WAHA foi removido.
- **Telegram:** bot e canal `t.me/radar_de_ativosEUA` funcionando, mensagens copiáveis.
- **WhatsApp, conversa individual** (menus numerados; `0` volta ao menu principal em qualquer tela):
  1. Analisar Ação (digita o ticker; análise com Snowflake, preço-alvo e resultados trimestrais)
  2. Buscar por Setor
  3. Maiores Altas
  4. Maiores Baixas
  5. Resumo do Dia
- Primeira mensagem de um número novo: boas-vindas + aviso dos 7 dias de teste + menu. Depois do teste, bloqueio com o Pix.
- Opção inexistente: aviso "Opção inválida" e o menu atual de novo.
- Depois de uma análise: `1` volta à lista de onde veio (setor, altas ou baixas; ou "Analisar outra ação" se o ticker foi digitado) e `0` vai ao menu principal.
- Comandos do dono no WhatsApp: `/stats`, `/usuarios`, `/relatorio`, `/liberar NUMERO DIAS`, `/grupos` (lista os grupos com o código `@g.us`).
- **Campanha da Meta (atendimento humano):** mensagem com `CRITÉRIOS`, `TRAVEI`, `CÂMBIO`, `DIVIDENDOS` ou `PLANO` (em qualquer parte do texto, com ou sem acento, maiúscula ou minúscula) **não é respondida pelo bot**, e o contato fica em silêncio por 7 dias, para o bot não interromper a conversa com respostas como "ok" ou "sim". O contato não é cadastrado e não inicia o teste de 7 dias. Quem já usa o bot não é afetado, exceto o dono (para poder testar). Comandos do dono: `/silenciar NUMERO [dias]` (silencia à mão um contato, útil quando você assume uma conversa) e `/reativar NUMERO` (volta a atender). A mensagem padrão do anúncio do Instagram (`Olá! Posso ter mais informações sobre isso?`) também está nas palavras-chave: se o lead não escolher uma das mensagens sugeridas, o bot continua calado. A uazapi não informa se a conversa veio de um anúncio, então a detecção é só pelo texto; mensagens de anúncio com outro texto padrão precisam ser incluídas em `WHATSAPP_SILENCE_KEYWORDS`. Opcional no `.env`: `WHATSAPP_SILENCE_KEYWORDS` (lista separada por vírgula, sem acento) e `WHATSAPP_SILENCE_DAYS`.
- **WhatsApp, grupo:** recebe as postagens agendadas, sem rodapé e sem prévia de link. Horários de Brasília: 10h30 (First Look + altas e baixas), 12h00 (altas e baixas), 20h30 (Market Today + altas e baixas). Não posta em fins de semana nem feriados nacionais. O grupo não responde a comandos escritos nele.
- A tradução das notícias é feita uma vez e usada pelo canal do Telegram e pelo grupo do WhatsApp.

## Variáveis do `.env` do servidor (só os nomes; nunca colar valores no chat)

`TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_URL`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_CHANNEL_ID`, `OWNER_CHAT_ID`, `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `ALPHA_VANTAGE_API_KEY`, `ANTHROPIC_API_KEY`, `PIX_KEY`, `MONTHLY_PRICE`, `UAZAPI_URL` (`https://radardeativos.uazapi.com`), `UAZAPI_TOKEN` (token da **instância**), `UAZAPI_ADMIN_TOKEN` (administrador, só para consultas), `WHATSAPP_OWNER_PHONE`, `WHATSAPP_GROUP_ID`; opcionais: `WHATSAPP_SILENCE_KEYWORDS`, `WHATSAPP_SILENCE_DAYS`, `WHATSAPP_GROUP_CTA`.

- Não existir `WHATSAPP_ENV=local` no servidor: esse valor desliga os envios de verdade (só mostra no log).
- Restos da época da Meta (`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_TEST_*`) não são mais usados e podem ser apagados.
- Existe a cópia `.env.bak` no servidor (guarda segredos): nunca usar `git add .` lá.

## Rotina de atualização no servidor

```bash
cd /opt/analise-acoes
git stash && git pull origin versao_whatsapp_uazapi && git stash pop
docker compose up -d --build
docker compose logs --tail=15 api
```

O `git stash` preserva o ajuste do `nginx.conf` (próxima seção). Nos logs do `api`, as linhas esperadas são:
`[whatsapp] Webhook configurado: https://radar-ativos.duckdns.org/webhook/whatsapp`, `[telegram] Bot iniciado.` e `[canal] Jobs agendados: 10h30, 12h00, 20h30 BRT.`
Os logs saem vazios se você consultar logo depois do `up`: espere alguns segundos.

## Alteração local fora do git (importante)

`nginx/nginx.conf` no servidor foi editado à mão: o texto `SEU_DOMINIO` foi trocado por `radar-ativos.duckdns.org`. O repositório guarda a versão genérica. Um `git checkout`, `git reset --hard` ou troca de branch sem `git stash` apaga a correção e derruba o nginx.

Para refazer:
```bash
cd /opt/analise-acoes
sed -i 's/SEU_DOMINIO/radar-ativos.duckdns.org/g' nginx/nginx.conf
docker compose restart nginx
```

## Como conferir se as postagens agendadas funcionam

Agora, no servidor: `docker compose logs api 2>&1 | grep -E "Jobs agendados|Webhook configurado|Bot iniciado"` e `docker compose exec api printenv WHATSAPP_GROUP_ID` (deve mostrar o código do grupo).

Depois de cada horário (por exemplo, às 10h40 BRT): `docker compose logs --since 3h api | grep -E "\[canal\]|\[grupo\]"`. O esperado é `[canal] Job manhã iniciado.` e `[grupo] Postagem no WhatsApp concluída.`. Mensagens possíveis:
- `Job ... ignorado (FDS/feriado)`: dia sem postagem, é o comportamento esperado.
- `Email '...' não contém 'First Look' — pulando notícias`: o email do GuruFocus ainda não tinha chegado; só as altas e baixas são postadas. Era o problema original do horário de verão dos EUA.
- `[grupo] Erro ao postar no WhatsApp: ...`: falha no envio ao grupo. Conferir se a instância está `connected` (`/instance/status`) e se o bot ainda é membro do grupo.

Disparo manual de teste (posta no grupo de verdade):
```bash
docker compose exec api python -c "import asyncio, main; asyncio.run(main._whatsapp_group_post(None))"
docker compose exec api python -c "import asyncio, whatsapp_handler as wa; asyncio.run(wa.wa_post_news(''))"
```

## Erros encontrados e correções

1. **Canal sem o resumo do dia (horário de verão dos EUA):** o job rodava antes do email do GuruFocus chegar. Corrigido: jobs às 10h30 e 20h30 BRT (13:30 e 23:30 UTC).
2. **Postagens em fim de semana e feriado:** adicionado filtro `_is_market_day()` com a biblioteca `holidays`.
3. **`ModuleNotFoundError: holidays`:** o pacote tinha sido adicionado ao `requirements.txt` da raiz, mas o Docker usa `sales-synergy-analyzer/requirements.txt`. Corrigido no arquivo certo.
4. **`holidays.Brazil(state="BR")`:** "BR" é código de país, não de estado. Correto: `holidays.Brazil()`.
5. **"Message is too long" no canal:** itens acima de 500 caracteres são truncados e o limite de cada mensagem desconta o rodapé. Vale para o canal e para o grupo.
6. **WhatsApp (Meta): comandos de admin bloqueados por falta de assinatura:** a checagem de acesso rodava antes dos comandos de admin. Agora os comandos de admin vêm primeiro.
7. **WhatsApp: `/liberar` não funcionava (9º dígito):** o WhatsApp pode entregar celulares brasileiros sem o 9º dígito (`5585 9XXXXXXX` chega como `5585 XXXXXXX`). O `/liberar`, a checagem de acesso e o reconhecimento do dono comparam as duas formas (`_wa_phones_match`).
8. **WhatsApp (Meta) parou de responder:** o servidor tinha sido colocado numa branch sem o webhook, a Meta recebeu 404 e suspendeu as entregas. Depois o webhook ficou desconfigurado. Motivo da troca de API.
9. **WAHA abandonado:** a porta 3000 estava ocupada por um `ssh -L` aberto dentro do próprio servidor, e as credenciais mudavam a cada reinício porque `WAHA_API_KEY` estava vazia. Decisão: usar a uazapi.
10. **Telegram em produção parou (causa dupla):**
    - O `nginx.conf` do servidor voltou ao texto `SEU_DOMINIO` (consequência de `git reset --hard`/checkout), então o nginx entrava em loop de reinício.
    - O certificado Let's Encrypt venceu em 16/11/2026. A renovação automática falhava porque o certbot usa o modo `standalone` (precisa da porta 80) e o nginx ocupava a porta.
    - Correção: renovação manual com `--pre-hook` (para o nginx) e `--post-hook` (liga o nginx), salvos na configuração de renovação. Novo vencimento: 21/02/2027.
11. **Cópia de mensagens bloqueada no Telegram:** o bot usava `Defaults(protect_content=True)`. Agora é `False`. Mensagens antigas continuam protegidas, porque a proteção é gravada no envio.
12. **uazapi, `401` ao conferir o token:** o token guardado era o de administrador e o servidor certo era `radardeativos.uazapi.com` (não `free.uazapi.com`). O token da instância é obtido com `GET /instance/all` usando o header `admintoken`; a API usa o header `token` para as operações da instância.
13. **`/grupos` tratado como mensagem comum:** `WHATSAPP_OWNER_PHONE` estava com o número do bot e não com o pessoal. Corrigido.
14. **Cartão do Telegram nas mensagens do grupo:** vinha da prévia automática do link do rodapé. Agora toda mensagem sai com `linkPreview: false` e o rodapé do grupo foi removido (opcional por `WHATSAPP_GROUP_CTA`).
15. **WhatsApp sem os resultados trimestrais** (LPA e receita) que o Telegram mostra: adicionados à análise.
16. **`git pull` local bloqueado:** o `main.py` local tinha só a correção do `holidays`, já presente na versão nova; foi descartado com `git restore` e o pull passou.
17. **`menu` digitado no pedido de ticker era analisado como ticker:** agora `0`, `menu` e `voltar` voltam ao menu também nessa tela.

## Pendências

1. **Landing page:** repositório novo (por exemplo `radar-de-ativos-site`), hospedagem gratuita (GitHub Pages ou Cloudflare Pages), com links para o bot do Telegram, o canal e, depois, o WhatsApp, mais o preço (R$ 9,90/mês, 7 dias grátis, Pix com liberação manual). Aguardando: nome do repositório, domínio (começar pelo endereço gratuito) e se o WhatsApp entra agora.
2. O grupo do WhatsApp só recebe postagens agendadas; responder a comandos dentro do grupo não foi implementado.
3. Confirmar nos logs que a primeira postagem agendada de cada horário chegou ao grupo (ver "Como conferir").
4. Decidir se o domínio real entra no repositório (`nginx.conf`) para não depender do `sed` manual.
5. Conferir em cerca de 60 dias se a renovação automática do certificado funcionou (`certbot renew --dry-run`).
6. Limpeza no servidor: apagar as variáveis da Meta do `.env` e, quando não precisar mais, o `.env.bak`.
7. Risco a lembrar: a uazapi usa o protocolo não oficial do WhatsApp Web, então existe risco de banimento do número. Evitar mensagens em massa e mensagens para quem não conversou com o bot.

## Regras de trabalho combinadas

- Sempre informar o endereço do servidor (`169.58.200.239`) quando um comando for para o servidor.
- Conferir a branch correta antes de editar.
- Não presumir: se faltar informação (tela, documentação, formato de API), perguntar ou pedir o trecho.
- Tokens e senhas nunca no chat: editar o `.env` direto no servidor.
- Ajustes de comportamento do bot: um de cada vez, só avançar quando o anterior for confirmado.
