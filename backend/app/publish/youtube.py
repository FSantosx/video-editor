"""Integração com a API do YouTube: login (OAuth 2.0) e upload com publicação programada.

Fluxo de login: /youtube/connect devolve a URL do Google; o usuário autoriza e o Google
volta em /youtube/callback, que troca o código pelo token (guardado na pasta da conta,
com o refresh token para não precisar logar de novo). Cada conta tem o próprio canal.

Atenção: projetos da API não auditados pelo Google só conseguem enviar vídeos PRIVADOS,
e o publishAt não tem efeito. Por isso o envio automático só acontece com
YOUTUBE_AUDITED=1; antes disso, só o envio de teste (privado), manual.
"""
import json
import logging
import secrets
import time

from .. import config
from ..accounts import PRINCIPAL_ID, user_dir, user_file

log = logging.getLogger("youtube")
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
STATE_TTL_S = 15 * 60


class YouTubeError(RuntimeError):
    pass


def configured() -> bool:
    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET and config.PUBLIC_URL)


def redirect_uri() -> str:
    return f"{config.PUBLIC_URL}/youtube/callback"


def _token_path(owner: str):
    return user_file(owner, "youtube_token.json")


def _channel_path(owner: str):
    return user_file(owner, "youtube_channel.json")


def _own_path(owner: str, name: str):
    """Onde gravar: sempre na pasta da conta (o legado da raiz só é lido)."""
    return user_dir(owner) / name


def _states_path():
    return config.DATA_DIR / "youtube_oauth_states.json"


def _client_config() -> dict:
    return {"web": {
        "client_id": config.GOOGLE_CLIENT_ID,
        "client_secret": config.GOOGLE_CLIENT_SECRET,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": [redirect_uri()],
    }}


def _flow(state: str | None = None):
    from google_auth_oauthlib.flow import Flow

    return Flow.from_client_config(_client_config(), scopes=SCOPES, state=state,
                                   redirect_uri=redirect_uri())


# ---------------------------------------------------------------- login

def start_auth(owner: str = PRINCIPAL_ID) -> str:
    """URL de autorização do Google. Guarda state + code_verifier (PKCE) para o retorno."""
    if not configured():
        raise YouTubeError("defina GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET e PUBLIC_URL")
    state = secrets.token_urlsafe(24)
    flow = _flow(state)
    url, _ = flow.authorization_url(access_type="offline", prompt="consent",
                                    include_granted_scopes="true", state=state)
    states = _read_json(_states_path(), {})
    now = time.time()
    states = {k: v for k, v in states.items() if now - v["at"] < STATE_TTL_S}
    states[state] = {"at": now, "verifier": getattr(flow, "code_verifier", None),
                     "owner": owner}
    _write_json(_states_path(), states)
    return url


def finish_auth(state: str, code: str) -> dict:
    states = _read_json(_states_path(), {})
    pending = states.pop(state, None)
    _write_json(_states_path(), states)
    if not pending or time.time() - pending["at"] > STATE_TTL_S:
        raise YouTubeError("login expirado ou inválido; tente conectar de novo")
    flow = _flow(state)
    if pending.get("verifier"):
        flow.code_verifier = pending["verifier"]
    flow.fetch_token(code=code)
    creds = flow.credentials
    if not creds.refresh_token:
        raise YouTubeError("o Google não devolveu o refresh token; remova o acesso do app "
                           "em myaccount.google.com/permissions e conecte de novo")
    owner = pending.get("owner", PRINCIPAL_ID)
    _write_json(_own_path(owner, "youtube_token.json"), json.loads(creds.to_json()))
    info = channel_info(owner, force=True)
    log.info("YouTube conectado (%s): %s", owner, info.get("title"))
    return info


def disconnect(owner: str = PRINCIPAL_ID) -> None:
    for name in ("youtube_token.json", "youtube_channel.json"):
        _own_path(owner, name).unlink(missing_ok=True)
        if owner == PRINCIPAL_ID:  # arquivos de antes das contas
            (config.DATA_DIR / name).unlink(missing_ok=True)


def _credentials(owner: str):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    data = _read_json(_token_path(owner), None)
    if not data:
        raise YouTubeError("YouTube não conectado")
    creds = Credentials.from_authorized_user_info(data, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        _write_json(_own_path(owner, "youtube_token.json"), json.loads(creds.to_json()))
    return creds


def _service(owner: str):
    from googleapiclient.discovery import build

    return build("youtube", "v3", credentials=_credentials(owner), cache_discovery=False)


def channel_info(owner: str = PRINCIPAL_ID, force: bool = False) -> dict:
    if not force and (cached := _read_json(_channel_path(owner), None)):
        return cached
    resp = _service(owner).channels().list(part="snippet", mine=True).execute()
    items = resp.get("items") or []
    info = {"id": items[0]["id"], "title": items[0]["snippet"]["title"]} if items else {}
    _write_json(_own_path(owner, "youtube_channel.json"), info)
    return info


def status(owner: str = PRINCIPAL_ID) -> dict:
    connected = _token_path(owner).exists()
    channel = None
    if connected:
        try:
            channel = channel_info(owner)
        except Exception as exc:  # token revogado etc.: mostra como desconectado
            log.warning("falha ao ler o canal: %s", exc)
            connected = False
    return {"configured": configured(), "connected": connected, "channel": channel,
            "audited": config.YOUTUBE_AUDITED,
            "auto_upload": connected and config.YOUTUBE_AUDITED}


# ---------------------------------------------------------------- upload

def upload(owner: str, path, title: str, description: str, tags: list[str], publish_at: str | None,
           on_progress=None, thumbnail=None) -> str:
    """Envia o MP4. Com publish_at, fica privado até o horário e o YouTube publica sozinho.

    Retorna o id do vídeo no YouTube.
    """
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    status_body = {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
    if publish_at:
        status_body["publishAt"] = publish_at  # só vale com privacyStatus=private
    body = {
        "snippet": {"title": title, "description": description, "tags": tags,
                    "categoryId": config.YOUTUBE_CATEGORY_ID, "defaultLanguage": "pt-BR"},
        "status": status_body,
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024,
                            resumable=True)
    try:
        request = _service(owner).videos().insert(part="snippet,status", body=body,
                                             media_body=media)
        response = None
        while response is None:
            progress, response = request.next_chunk(num_retries=3)
            if progress and on_progress:
                on_progress(progress.progress())
    except HttpError as exc:
        reason = ""
        try:
            reason = json.loads(exc.content)["error"]["errors"][0]["reason"]
        except Exception:
            pass
        if reason in ("quotaExceeded", "uploadLimitExceeded"):
            raise YouTubeError("limite diário de envios do YouTube atingido; tente amanhã")
        raise YouTubeError(f"YouTube recusou o envio ({exc.status_code} {reason})".strip())
    if thumbnail:
        set_thumbnail(owner, response["id"], thumbnail)
    return response["id"]


def set_thumbnail(owner: str, video_id: str, path) -> bool:
    """Thumbnail personalizada. O YouTube só aceita de canal verificado (por telefone):
    se recusar, o vídeo continua no ar com a thumbnail automática."""
    from googleapiclient.http import MediaFileUpload

    try:
        _service(owner).thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(str(path), mimetype="image/jpeg")
        ).execute()
        return True
    except Exception as exc:
        log.warning("thumbnail recusada para %s (%s): verifique o canal em "
                    "youtube.com/verify", video_id, exc)
        return False


# ---------------------------------------------------------------- util

def _read_json(path, default):
    from .. import store

    return store._read(path, default)


def _write_json(path, data) -> None:
    from .. import store

    path.parent.mkdir(parents=True, exist_ok=True)
    store._write(path, data)
