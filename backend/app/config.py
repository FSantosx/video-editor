"""Configuração via variáveis de ambiente (no PC, vêm do desktop/config.env)."""
import os
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


DATA_DIR = Path(os.getenv("DATA_DIR", "./data")).resolve()
VIDEOS_DIR = DATA_DIR / "videos"

# Chave simples para proteger a API pública. Vazia = sem autenticação (só para dev).
API_KEY = os.getenv("API_KEY", "")

MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 2048)
WORKERS = _env_int("WORKERS", 1)  # quantos vídeos processar ao mesmo tempo

# Transcrição (faster-whisper). Padrão para servidor sem GPU: CPU + int8 (o PC usa CUDA).
# No PC com placa NVIDIA: WHISPER_DEVICE=cuda (ou auto), WHISPER_COMPUTE=float16.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")  # cpu | cuda | auto
WHISPER_COMPUTE = os.getenv("WHISPER_COMPUTE", "int8")
WHISPER_LANGUAGE = os.getenv("WHISPER_LANGUAGE", "pt") or None
# "whisper" (produção) ou "sidecar" (lê <video>.words.json; usado nos testes locais)
TRANSCRIBER = os.getenv("TRANSCRIBER", "whisper")

# Regras dos shorts
SHORT_MIN_S = _env_float("SHORT_MIN_S", 30)
SHORT_MAX_S = _env_float("SHORT_MAX_S", 60)
# Duração preferida (dentro de MIN/MAX). Feedback do YouTube: com 55s a retenção média
# ficou em 48,8%; cortes mais curtos seguram melhor até o fim.
SHORT_TARGET_S = _env_float("SHORT_TARGET_S", 38)
MAX_SHORTS = _env_int("MAX_SHORTS", 5)
PAUSE_CUT_S = _env_float("PAUSE_CUT_S", 0.25)  # pausas maiores que isso viram corte seco

# Vídeo longo (16:9, 5 a 10 min) para o canal principal: o Claude monta a narrativa
# (abertura forte, trechos em ordem, capítulos, descrição e texto da thumbnail); sem chave,
# uma heurística escolhe o melhor bloco contínuo. Vídeos-fonte curtos demais não geram.
LONG_ENABLED = os.getenv("LONG_ENABLED", "1") == "1"
LONG_MIN_S = _env_float("LONG_MIN_S", 300)
LONG_MAX_S = _env_float("LONG_MAX_S", 600)
LONG_TARGET_S = _env_float("LONG_TARGET_S", 480)
LONG_MAX_PER_VIDEO = _env_int("LONG_MAX_PER_VIDEO", 2)  # um podcast de 2h rende 2 longos
# Vídeo longo corta só pausas maiores (ritmo de conversa, não de short)
LONG_PAUSE_CUT_S = _env_float("LONG_PAUSE_CUT_S", 0.6)
LONG_COLD_OPEN_MIN_S = _env_float("LONG_COLD_OPEN_MIN_S", 6)
LONG_COLD_OPEN_MAX_S = _env_float("LONG_COLD_OPEN_MAX_S", 30)
# Crédito da fonte no fim da descrição (ex.: "Corte do Flow Podcast. Episódio completo no canal do Flow.")
SOURCE_CREDIT = os.getenv("SOURCE_CREDIT", "")

# Chamada no final do corte (pede comentário: ajuda a completar o vídeo e engajar)
CTA_ENABLED = os.getenv("CTA_ENABLED", "1") == "1"
CTA_TEXT = os.getenv("CTA_TEXT", "E você, o que acha? Comenta aí!")
CTA_SECONDS = _env_float("CTA_SECONDS", 3.0)

# Abertura com teaser: o short começa com o momento mais forte do trecho e depois volta
# ao início (ataca quem desliza nos primeiros segundos)
TEASER_ENABLED = os.getenv("TEASER_ENABLED", "1") == "1"
TEASER_MAX_S = _env_float("TEASER_MAX_S", 3.5)
TEASER_ZOOM = _env_float("TEASER_ZOOM", 1.08)  # leve zoom para marcar que é uma prévia

# Zoom dinâmico: clips do corte alternam entre enquadramento normal e "punch-in"
# (cada jump cut vira uma mudança de enquadramento, o que esconde o pulo e dá ritmo)
ZOOM_ENABLED = os.getenv("ZOOM_ENABLED", "1") == "1"
ZOOM_PUNCH = _env_float("ZOOM_PUNCH", 1.12)
ZOOM_FOCUS_Y = _env_float("ZOOM_FOCUS_Y", 0.4)  # o zoom mira um pouco acima do centro (rosto)

# Final em loop (exige teaser): o corte termina logo antes da frase do teaser; ao recomeçar,
# o teaser soa como a continuação da última frase e a pessoa assiste de novo
LOOP_ENABLED = os.getenv("LOOP_ENABLED", "1") == "1"
LOOP_TEASER_FROM = _env_float("LOOP_TEASER_FROM", 0.55)  # teaser do loop vem do fim do trecho
# o loop não pode deixar o corte abaixo da duração mínima
LOOP_MIN_S = _env_float("LOOP_MIN_S", SHORT_MIN_S)

# Título de gancho (texto na tela) e título do post. auto = Claude se houver
# ANTHROPIC_API_KEY, senão heurística; llm = sempre tenta o Claude; heuristic = nunca usa
TITLES_ENGINE = os.getenv("TITLES_ENGINE", "auto")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.getenv("CLAUDE_EFFORT", "medium")

# Publicação no YouTube
# Horários padrão (no fuso PUBLISH_TZ) em que a fila encaixa os cortes
PUBLISH_SLOTS = [s.strip() for s in os.getenv("PUBLISH_SLOTS", "12:00,18:00,21:00").split(",")
                 if s.strip()]
# Horários dos vídeos longos: diferentes dos Shorts, para não saírem juntos
PUBLISH_LONG_SLOTS = [s.strip() for s in os.getenv("PUBLISH_LONG_SLOTS", "19:30").split(",")
                      if s.strip()]
PUBLISH_LONG_HASHTAGS = os.getenv("PUBLISH_LONG_HASHTAGS", "")
PUBLISH_TZ = os.getenv("PUBLISH_TZ", "America/Sao_Paulo")
PUBLISH_HASHTAGS = os.getenv("PUBLISH_HASHTAGS", "#shorts")  # sempre no fim da descrição
# Integração com a API do YouTube (OAuth). Sem isso, a fila funciona no modo assistido.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
# URL do servidor para o retorno do login do Google. No PC, o padrão é http://localhost:PORT
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
# Projetos não auditados pelo Google só conseguem enviar vídeos privados (e o publishAt
# não tem efeito). Mude para 1 quando a auditoria da API for aprovada.
YOUTUBE_AUDITED = os.getenv("YOUTUBE_AUDITED", "0") == "1"
YOUTUBE_CATEGORY_ID = os.getenv("YOUTUBE_CATEGORY_ID", "25")  # 25 = Notícias e política

# Versão do pipeline de edição: aumente quando a forma de gerar os cortes mudar.
# Vídeos processados com versão menor aparecem como "desatualizados" e podem ser
# reprocessados (sem transcrever de novo).
# 1 = MVP · 2 = retenção (38s, final conclusivo, chamada) · 3 = teaser · 4 = gancho
# 5 = zoom dinâmico + final em loop · 6 = loop no tempo editado (liga em ~90% dos cortes)
# 7 = vídeo longo 16:9 com capítulos e thumbnail
PIPELINE_VERSION = 7

# Formatos gerados para cada trecho escolhido (largura x altura da saída)
FORMAT_SIZES = {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080)}
FORMATS = [f.strip() for f in os.getenv("FORMATS", "9:16").split(",") if f.strip()]
SHORT_FORMATS = ("9:16", "1:1")  # o 16:9 é só do vídeo longo (LONG_ENABLED)
_unknown = set(FORMATS) - set(SHORT_FORMATS)
if _unknown or not FORMATS:
    raise ValueError(f"FORMATS inválido: {_unknown or 'vazio'}; opções: {', '.join(SHORT_FORMATS)}")

# Render
OUT_FPS = 30
# libx264 (CPU) | h264_nvenc (placa NVIDIA) | auto (usa NVENC se o ffmpeg e a placa suportarem)
VIDEO_ENCODER = os.getenv("VIDEO_ENCODER", "libx264")
X264_PRESET = os.getenv("X264_PRESET", "veryfast")
X264_CRF = os.getenv("X264_CRF", "21")
NVENC_PRESET = os.getenv("NVENC_PRESET", "p5")
NVENC_CQ = os.getenv("NVENC_CQ", "21")
CAPTION_FONT = os.getenv("CAPTION_FONT", "DejaVu Sans")

# Modo desktop (PC local): serve a interface web e libera ações locais (abrir pasta)
DESKTOP_MODE = os.getenv("DESKTOP_MODE", "") == "1"
if DESKTOP_MODE and not PUBLIC_URL:  # login do Google volta para a interface local
    PUBLIC_URL = f"http://localhost:{os.getenv('PORT', '8765')}"
WEB_DIR = Path(os.getenv("WEB_DIR", Path(__file__).resolve().parents[2] / "desktop" / "web"))
