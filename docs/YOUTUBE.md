# Publicação no YouTube

O servidor tem uma **agenda de publicação** (API abaixo) com dois modos:

| Modo | Quando | Como funciona |
|---|---|---|
| **Assistido** | Sempre disponível (padrão) | Você agenda os cortes e eles entram nos próximos horários livres (12h, 18h e 21h, editáveis), com título, descrição e hashtags prontos. Você posta pelo YouTube (app ou Studio) e marca como postado (`PATCH status=posted`). |
| **Automático (API)** | Canal conectado **e** auditoria do Google aprovada | Ao agendar, o servidor já envia o vídeo com publicação programada (`publishAt`). O próprio YouTube publica no horário, sem precisar do servidor ligado. |

Os lembretes no celular eram feitos pelo app Android, que foi removido do repositório.
Cada conta (chave de acesso) tem a própria agenda, horários e canal conectado.

## Por que existe o modo assistido: a auditoria do Google

Projetos da API do YouTube criados depois de julho de 2020 que **não passaram pela
auditoria de conformidade do Google** só conseguem enviar vídeos **privados**: o YouTube
ignora o pedido de público ou programado. Segundo relatos, vídeos travados assim não podem
ser liberados depois, só reenviados. A auditoria é gratuita, mas leva de semanas a meses.

Por isso o modo automático só liga com `YOUTUBE_AUDITED=1`. Até lá, existe o
**envio de teste** (`POST /publish/queue/{id}/upload`, sai privado) para conferir a conexão.

## Passo a passo

### 1. Projeto no Google Cloud (uma vez)

1. Acesse **console.cloud.google.com** e crie um projeto (ex.: `video-editor-cortes`).
2. **APIs e serviços → Biblioteca**: ative a **YouTube Data API v3**.
3. **APIs e serviços → Tela de consentimento OAuth** (ou "Google Auth Platform"):
   - Tipo: **Externo**.
   - Nome do app, e-mail de suporte e e-mail do desenvolvedor.
   - Escopos: `youtube.upload` e `youtube.readonly`.
   - **Usuários de teste**: adicione o e-mail da conta dona do canal (enquanto o app
     estiver em modo de teste, só esses e-mails conseguem conectar).
4. **APIs e serviços → Credenciais → Criar credenciais → ID do cliente OAuth**:
   - Tipo: **Aplicativo da Web**.
   - **URIs de redirecionamento autorizados**:
     `http://localhost:8765/youtube/callback` (no PC; troque a porta se mudou `PORT`).
     O servidor mostra a URI exata em `GET /youtube/status`, no campo `redirect_uri`.
   - Copie o **ID do cliente** e a **chave secreta**.

### 2. Configuração no PC (`desktop\config.env`, depois reinicie com `Iniciar.bat`)

| Variável | Valor |
|---|---|
| `GOOGLE_CLIENT_ID` | ID do cliente OAuth |
| `GOOGLE_CLIENT_SECRET` | chave secreta do cliente |
| `PUBLIC_URL` | opcional; no PC o padrão é `http://localhost:8765` |
| `YOUTUBE_AUDITED` | `0` (mude para `1` quando a auditoria for aprovada) |
| `YOUTUBE_CATEGORY_ID` | opcional; padrão `25` (Notícias e política). `22` = Pessoas e blogs, `24` = Entretenimento |
| `PUBLISH_SLOTS` | opcional; padrão `12:00,18:00,21:00` (também dá para mudar por conta em `PUT /publish/settings`) |
| `PUBLISH_LONG_SLOTS` | opcional; padrão `19:30`. Horários dos vídeos longos: precisam ser diferentes dos Shorts |
| `PUBLISH_TZ` | opcional; padrão `America/Sao_Paulo` |

### 3. Conectar o canal

Abra no navegador, com a chave da conta:

```
http://localhost:8765/youtube/connect?redirect=true
```

(Num servidor com `API_KEY`, acrescente `&key=SUA_CHAVE`.)

O login do Google abre; autorize com a conta do canal. A página final mostra
"Canal conectado". Confira em `GET /youtube/status`.

### 4. Pedir a auditoria

No Google, procure o formulário **"YouTube API Services - Audit and Quota Extension"**
(está na documentação da YouTube Data API, em *Quota and Compliance Audits*). Informe:

- o **número do projeto** do Google Cloud do passo 1;
- **o que o app faz**: "ferramenta própria que gera cortes curtos dos meus vídeos e os
  publica/agenda no meu próprio canal";
- que o app é de **uso interno**, só no **seu canal**, e não coleta dados de terceiros;
- o fluxo do usuário, com prints (agenda, tela de postagem, login do Google).

Quando aprovarem, mude `YOUTUBE_AUDITED=1` no `config.env` e reinicie. A partir daí,
agendar um corte já o envia ao YouTube com o horário programado.

## Vídeos longos

Entram na mesma fila (`{"video_id": "...", "format": "16:9"}` agenda todos os longos prontos) e
vão para os horários de `long_slots`, separados dos Shorts. A descrição já sai com resumo,
capítulos (`00:00 ...`), o crédito de `SOURCE_CREDIT` e sem `#shorts`.

No envio pela API, a thumbnail 1280x720 sobe junto. O YouTube só aceita thumbnail
personalizada de **canal verificado** (youtube.com/verify, por telefone); sem isso o vídeo sobe
com a thumbnail automática e o aviso fica no log.

## Limites

- **Cota diária:** as fontes divergem (de cerca de 6 a 100 envios por dia na cota padrão).
  Isso cobre a meta de 2 a 3 Shorts por dia. Se estourar, o item fica com
  "limite diário de envios do YouTube atingido; tente amanhã".
- **Título:** até 100 caracteres. **Descrição:** até 5.000 (o servidor inclui trecho, chamada
  para comentar e hashtags, com `#shorts`).
- **Shorts:** vídeo vertical de até 3 minutos já é classificado como Short pelo YouTube.

## API do servidor

| Método | Rota | O que faz |
|---|---|---|
| `GET` | `/publish/settings` | horários, fuso, próximos horários livres e status do YouTube |
| `PUT` | `/publish/settings` | `{"slots": ["12:00", "18:00"]}` e/ou `{"long_slots": ["19:30"]}` |
| `GET` | `/publish/queue` | fila (ativos + postados nos últimos 3 dias) |
| `POST` | `/publish/queue` | `{"video_id": "...", "short_ids": [1, 3]}` (sem `short_ids`: todos os 9:16 prontos) ou `slot_at` para horário específico |
| `PATCH` | `/publish/queue/{id}` | `slot_at`, `title`, `description`, `status` (`posted` / `skipped`) |
| `DELETE` | `/publish/queue/{id}` | tira da fila |
| `POST` | `/publish/queue/{id}/upload` | envio manual (teste privado sem auditoria) |
| `GET` | `/youtube/status`, `/youtube/connect` | status / URL de login do Google |
| `POST` | `/youtube/disconnect` | remove o acesso guardado |
