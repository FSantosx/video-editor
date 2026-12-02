"""API HTTP consumida pelo app Android.

Fluxo:
  POST  /videos                         upload -> análise -> shorts renderizados sozinhos
  GET   /videos/{id}                    status/progresso + lista de shorts (JSON de edição)
  PATCH /videos/{id}/shorts/{n}         edita título/início/fim/legendas -> re-render
  GET   /videos/{id}/shorts/{n}/video   MP4 final (aceita Range, dá para tocar em streaming)
"""
import logging
import os
import shutil
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, jobs, store
from . import accounts
from .accounts import current_user, require_admin
from .auth import require_key
from .publish.routes import router as publish_router
from .pipeline import render, titles, transcribe
from .pipeline.edit import apply_window, render_clips, update_duration
from .pipeline.longform import refresh_long
from .pipeline.teaser import apply_loop, build_teaser

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    jobs.resume_pending()
    if config.DESKTOP_MODE and config.TRANSCRIBER == "whisper":
        # Carrega o modelo em segundo plano: a 1ª análise não espera e a interface já
        # mostra se ficou na GPU ou na CPU
        threading.Thread(target=transcribe._whisper_model, daemon=True).start()
    yield


app = FastAPI(title="Video Editor - Shorts", version="0.1.0", lifespan=lifespan)



def _video_or_404(vid: str, user: dict) -> dict:
    """Vídeo da conta. Vídeo de outra conta responde 404, como se não existisse."""
    try:
        video = store.get_video(vid)
    except KeyError:
        raise HTTPException(404, "vídeo não encontrado")
    if not accounts.owns(user, video):
        raise HTTPException(404, "vídeo não encontrado")
    return video


def _short_or_404(vid: str, sid: int, user: dict) -> dict:
    _video_or_404(vid, user)
    try:
        return store.get_short(vid, sid)
    except KeyError:
        raise HTTPException(404, "short não encontrado")


@app.get("/health")
def health():
    return {"ok": True}


def _with_shorts(video: dict) -> dict:
    """Vídeo + cortes + aviso se os cortes vieram de uma versão antiga do pipeline."""
    outdated = (video.get("status") == "ready"
                and video.get("pipeline_version", 1) < config.PIPELINE_VERSION)
    return {**video, "shorts": store.get_shorts(video["id"]), "outdated": outdated}


@app.get("/videos")
def list_videos(user: dict = Depends(current_user)):
    return [_with_shorts(v) for v in store.list_videos(owner=user["id"])]


@app.post("/videos", status_code=201)
def upload_video(file: UploadFile = File(...), user: dict = Depends(current_user)):
    ext = Path(file.filename or "").suffix.lower() or ".mp4"
    if ext not in ALLOWED_EXT:
        raise HTTPException(415, f"formato não suportado: {ext}")

    video = store.create_video(file.filename or f"video{ext}", owner=user["id"])
    dest = store.video_dir(video["id"]) / f"source{ext}"
    limit, written = config.MAX_UPLOAD_MB * 1024 * 1024, 0
    try:
        with dest.open("wb") as out:
            while chunk := file.file.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    raise HTTPException(413, f"arquivo maior que {config.MAX_UPLOAD_MB} MB")
                out.write(chunk)
    except BaseException:
        store.delete_video(video["id"])
        raise
    store.update_video(video["id"], size_bytes=written)
    jobs.submit_analysis(video["id"])
    return store.get_video(video["id"])


@app.get("/videos/{vid}")
def get_video(vid: str, user: dict = Depends(current_user)):
    return _with_shorts(_video_or_404(vid, user))


@app.delete("/videos/{vid}", status_code=204)
def delete_video(vid: str, user: dict = Depends(current_user)):
    _video_or_404(vid, user)
    store.delete_video(vid)


@app.get("/videos/{vid}/transcript")
def get_transcript(vid: str, user: dict = Depends(current_user)):
    _video_or_404(vid, user)
    analysis = store.get_analysis(vid)
    if analysis is None:
        raise HTTPException(409, "transcrição ainda não terminou")
    return {"language": analysis.get("language"), "words": analysis["words"]}


@app.post("/videos/{vid}/reanalyze")
def reanalyze(vid: str, user: dict = Depends(current_user)):
    """Refaz a seleção e os cortes com a versão atual (sem transcrever de novo).

    Serve para aplicar novidades (teaser, gancho, zoom, loop...) a vídeos já processados.
    """
    video = _video_or_404(vid, user)
    if video["status"] in ("queued", "analyzing", "uploading"):
        raise HTTPException(409, "o vídeo ainda está sendo processado")
    jobs.submit_analysis(vid)
    return _with_shorts(store.get_video(vid))


class ShortPatch(BaseModel):
    title: str | None = Field(None, max_length=120)
    # texto de gancho na tela (vazio = mostra o título)
    hook: str | None = Field(None, max_length=60)
    start: float | None = Field(None, ge=0)
    end: float | None = Field(None, gt=0)
    captions: bool | None = None
    title_overlay: bool | None = None
    # centro horizontal do recorte (0-1) para todos os clips; null volta ao automático
    crop_center: float | None = Field(None, ge=0, le=1)
    auto_reframe: bool | None = None
    # chamada no final do corte (ex.: "E você, o que acha? Comenta aí!")
    cta: bool | None = None
    cta_text: str | None = Field(None, max_length=80)
    # abertura com teaser (momento mais forte do trecho antes do início)
    teaser: bool | None = None
    # final em loop (o corte termina antes do teaser; ao recomeçar, o teaser continua a fala)
    loop: bool | None = None
    # zoom dinâmico (alterna enquadramento normal / punch-in a cada corte)
    zoom: bool | None = None
    # aplica também aos outros formatos do mesmo trecho (ex.: o 1:1 do mesmo 9:16)
    sync_group: bool = False
    # só no vídeo longo: descrição do post, texto e frame (tempo do original) da thumbnail
    description: str | None = Field(None, max_length=4000)
    thumb_text: str | None = Field(None, max_length=40)
    thumb_frame_at: float | None = Field(None, ge=0)


@app.patch("/videos/{vid}/shorts/{sid}")
def patch_short(vid: str, sid: int, patch: ShortPatch, user: dict = Depends(current_user)):
    short = _short_or_404(vid, sid, user)
    if short.get("kind") == "long":
        return _patch_long(vid, sid, short, patch)
    meta = store.get_video(vid)["meta"]
    analysis = store.get_analysis(vid)
    words, energy = analysis["words"], analysis.get("energy", [])

    start = patch.start if patch.start is not None else short["window"]["start"]
    end = patch.end if patch.end is not None else short["window"]["end"]
    if end <= start:
        raise HTTPException(422, "end precisa ser maior que start")
    if end - start > 180:
        raise HTTPException(422, "trecho máximo de 180s")
    if end > meta["duration"] + 0.5:
        raise HTTPException(422, "end além do fim do vídeo")

    window_changed = patch.start is not None or patch.end is not None
    looping_now = (short.get("loop") or {}).get("enabled", False)
    wants_loop = patch.loop if patch.loop is not None else looping_now
    new_teaser = None
    # Ligar o loop pede um teaser do fim do trecho (o corte termina antes dele)
    if (window_changed or (patch.loop and not looping_now)
            or (patch.teaser and not (short.get("teaser") or {}).get("clips"))):
        new_teaser = build_teaser(words, energy, [{"start": start, "end": end}],
                                  for_loop=bool(wants_loop))
        if (patch.teaser or patch.loop) and not new_teaser["clips"]:
            raise HTTPException(422, "não achei um bom momento para o teaser neste trecho")
        if patch.loop:
            new_teaser["enabled"] = True

    def mutate(s):
        if window_changed:
            apply_window(s, words, start, end, teaser=new_teaser)
            if not s["clips"]:
                raise HTTPException(422, "não há fala nesse intervalo")
        elif new_teaser is not None:
            s["teaser"] = new_teaser
        if patch.teaser is not None:
            s.setdefault("teaser", {"enabled": False, "clips": [], "text": ""})
            s["teaser"]["enabled"] = patch.teaser and bool(s["teaser"]["clips"])
        if window_changed or patch.loop is not None or patch.teaser is not None:
            if not apply_loop(s, bool(wants_loop)) and patch.loop:
                raise HTTPException(422, f"com o loop o corte ficaria com menos de "
                                         f"{config.LOOP_MIN_S:.0f}s; aumente o trecho")
        if patch.zoom is not None:
            s["zoom"] = {"enabled": patch.zoom}
        update_duration(s)
        if patch.title is not None:
            s["title"] = patch.title.strip()
        if patch.hook is not None:
            s["hook"] = " ".join(patch.hook.split()).upper()
        if patch.captions is not None:
            s["captions"]["enabled"] = patch.captions
        if patch.title_overlay is not None:
            s["title_overlay"]["enabled"] = patch.title_overlay
        if patch.cta is not None or patch.cta_text is not None:
            cta = s.setdefault("cta", {"enabled": config.CTA_ENABLED, "text": config.CTA_TEXT})
            if patch.cta is not None:
                cta["enabled"] = patch.cta
            if patch.cta_text is not None and patch.cta_text.strip():
                cta["text"] = patch.cta_text.strip()
        target_w, target_h = config.FORMAT_SIZES[s.get("format", "9:16")]
        if patch.auto_reframe:
            s["reframe"] = {"mode": "auto", "centers": []}
        elif (patch.crop_center is not None
              and meta["width"] / meta["height"] > target_w / target_h):
            s["reframe"] = {"mode": "crop", "centers": [patch.crop_center] * len(render_clips(s)),
                            "manual": True}
        # Teaser ligado/desligado muda o número de clips: ajusta os centros do recorte
        n = len(render_clips(s))
        if s["reframe"]["mode"] == "crop" and len(s["reframe"]["centers"]) != n:
            if s["reframe"].get("manual"):
                s["reframe"]["centers"] = [s["reframe"]["centers"][0]] * n
            else:
                s["reframe"] = {"mode": "auto", "centers": []}
        s["render"]["status"] = "pending"

    targets = [sid]
    if patch.sync_group:
        group = short.get("group", sid)
        targets += [s["id"] for s in store.get_shorts(vid)
                    if s.get("group", s["id"]) == group and s["id"] != sid]
    for target in targets:
        store.update_short(vid, target, mutate)
    for target in targets:
        jobs.submit_render(vid, target)
    return store.get_short(vid, sid)


def _patch_long(vid: str, sid: int, short: dict, patch: ShortPatch) -> dict:
    """Vídeo longo: título, descrição e thumbnail não pedem render; abertura, zoom e
    legendas pedem. Os trechos vêm do planejamento (o ajuste de início/fim é dos shorts)."""
    unsupported = [k for k in ("start", "end", "loop", "cta", "cta_text", "title_overlay", "hook")
                   if getattr(patch, k) is not None]
    if unsupported:
        raise HTTPException(422, f"não se aplica ao vídeo longo: {', '.join(unsupported)}")
    if patch.teaser and not (short.get("teaser") or {}).get("clips"):
        raise HTTPException(422, "este vídeo longo não tem abertura (cold open)")
    if patch.thumb_frame_at is not None and patch.thumb_frame_at > store.get_video(vid)["meta"]["duration"]:
        raise HTTPException(422, "thumb_frame_at além do fim do vídeo")
    rerender = any(getattr(patch, k) is not None for k in ("teaser", "zoom", "captions"))
    new_thumb = patch.thumb_text is not None or patch.thumb_frame_at is not None

    def mutate(s):
        if patch.title is not None:
            s["title"] = patch.title.strip()
        if patch.description is not None:
            s["description"] = patch.description.strip()
        if patch.thumb_text is not None:
            s["thumb_text"] = " ".join(patch.thumb_text.split()).upper()
        if patch.thumb_frame_at is not None:
            s["thumb_frame_at"] = patch.thumb_frame_at
        if patch.teaser is not None:
            s["teaser"]["enabled"] = patch.teaser
        if patch.zoom is not None:
            s["zoom"] = {"enabled": patch.zoom}
        if patch.captions is not None:
            s["captions"]["enabled"] = patch.captions
        refresh_long(s)
        if rerender:
            s["render"]["status"] = "pending"

    store.update_short(vid, sid, mutate)
    if rerender:
        jobs.submit_render(vid, sid)  # o render refaz a thumbnail junto
    elif new_thumb and short["render"].get("status") == "done":
        jobs.submit_thumbnail(vid, sid)
    return store.get_short(vid, sid)


@app.post("/videos/{vid}/shorts/{sid}/render")
def rerender(vid: str, sid: int, user: dict = Depends(current_user)):
    _short_or_404(vid, sid, user)
    jobs.submit_render(vid, sid)
    return store.get_short(vid, sid)


def _short_file(vid: str, sid: int, key: str, media_type: str, user: dict) -> FileResponse:
    short = _short_or_404(vid, sid, user)
    name = short["render"].get(key)
    path = store.video_dir(vid) / "shorts" / name if name else None
    if path is None or not path.exists():
        raise HTTPException(404, "ainda não renderizado")
    filename = None
    if key == "file" and short.get("kind") == "long":
        filename = f"video_longo_{short.get('group', sid)}.mp4"
    elif key == "file":  # ex.: corte_2_9x16.mp4
        filename = f"corte_{short.get('group', sid)}_{short.get('format', '9:16').replace(':', 'x')}.mp4"
    elif key == "thumbnail":
        filename = f"thumbnail_{short.get('group', sid)}.jpg"
    return FileResponse(path, media_type=media_type, filename=filename)


@app.get("/videos/{vid}/shorts/{sid}/video")
def short_video(vid: str, sid: int, user: dict = Depends(current_user)):
    return _short_file(vid, sid, "file", "video/mp4", user)


@app.get("/videos/{vid}/shorts/{sid}/thumb")
def short_thumb(vid: str, sid: int, user: dict = Depends(current_user)):
    return _short_file(vid, sid, "thumb", "image/jpeg", user)


@app.get("/videos/{vid}/shorts/{sid}/thumbnail")
def long_thumbnail(vid: str, sid: int, user: dict = Depends(current_user)):
    """Thumbnail 1280x720 do vídeo longo (para enviar ao YouTube)."""
    return _short_file(vid, sid, "thumbnail", "image/jpeg", user)


@app.get("/stats")
def stats(user: dict = Depends(current_user)):
    usage = shutil.disk_usage(config.DATA_DIR)
    return {"videos": len(store.list_videos(owner=user["id"])),
            "disk_free_gb": round(usage.free / 1e9, 2),
            "whisper_model": config.WHISPER_MODEL}


@app.get("/system", dependencies=[Depends(require_key)])
def system():
    """Configuração efetiva (mostrada na interface desktop)."""
    loaded = transcribe._whisper_model.cache_info().currsize > 0
    return {
        "desktop": config.DESKTOP_MODE,
        "formats": config.FORMATS,
        "pipeline_version": config.PIPELINE_VERSION,
        "long": {"enabled": config.LONG_ENABLED, "min_s": config.LONG_MIN_S,
                 "max_s": config.LONG_MAX_S},
        "features": {"teaser": config.TEASER_ENABLED, "loop": config.LOOP_ENABLED,
                     "zoom": config.ZOOM_ENABLED, "cta": config.CTA_ENABLED,
                     "titles": "llm" if titles.llm_available() else "heuristic"},
        "whisper_model": config.WHISPER_MODEL,
        "whisper_device": transcribe.describe_device() if loaded else config.WHISPER_DEVICE,
        "video_encoder": render.video_encoder(),
        "data_dir": str(config.DATA_DIR),
        "disk_free_gb": round(shutil.disk_usage(config.DATA_DIR).free / 1e9, 1),
    }


@app.post("/videos/{vid}/open-folder", status_code=204)
def open_folder(vid: str, user: dict = Depends(current_user)):
    """Só no modo desktop: abre a pasta dos shorts no Explorer."""
    if not config.DESKTOP_MODE:
        raise HTTPException(404)
    _video_or_404(vid, user)
    folder = store.video_dir(vid) / "shorts"
    if sys.platform == "win32":
        os.startfile(folder)  # noqa: S606 - caminho controlado pelo servidor
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])


# ---------------------------------------------------------------- contas

class NewUser(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


@app.get("/me")
def me(user: dict = Depends(current_user)):
    return {**user, "multi_user": bool(config.API_KEY)}


@app.get("/admin/users", dependencies=[Depends(require_admin)])
def admin_list_users():
    return [{k: v for k, v in u.items() if k != "token_hash"} for u in accounts.list_users()]


@app.post("/admin/users", status_code=201, dependencies=[Depends(require_admin)])
def admin_create_user(body: NewUser):
    """Cria uma conta e devolve a chave dela (mostrada só agora)."""
    if not config.API_KEY:
        raise HTTPException(409, "contas exigem API_KEY no servidor (no PC, é uma pessoa só)")
    try:
        user, token = accounts.create_user(body.name)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"user": user, "token": token}


@app.post("/admin/users/{user_id}/token", dependencies=[Depends(require_admin)])
def admin_rotate_token(user_id: str):
    """Gera uma chave nova para a conta (a antiga para de funcionar)."""
    try:
        return {"token": accounts.rotate_token(user_id)}
    except KeyError:
        raise HTTPException(404, "conta não encontrada")


@app.delete("/admin/users/{user_id}", status_code=204, dependencies=[Depends(require_admin)])
def admin_delete_user(user_id: str, purge: bool = False):
    try:
        accounts.delete_user(user_id, purge=purge)
    except KeyError:
        raise HTTPException(404, "conta não encontrada")


app.include_router(publish_router)

# Interface web local (desktop/web): registrada por último para não encobrir a API
if config.DESKTOP_MODE and config.WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=config.WEB_DIR, html=True), name="web")
