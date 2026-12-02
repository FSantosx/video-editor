"""Thumbnail do vídeo longo (1280x720, JPG): frame com rosto + texto grande.

No vídeo longo a thumbnail decide o clique mais que o título. Escolhe, entre frames
amostrados dos trechos do vídeo, o que tem o maior rosto em foco (rosto grande e nítido
= expressão legível no celular), recorta em 16:9 centrado no rosto, escurece a parte de
baixo e escreve o thumb_text em até 2 linhas, com contorno preto.
"""
import logging
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .reframe import DETECT_WIDTH, _detector, _frame_reader

log = logging.getLogger("thumbnail")

SIZE = (1280, 720)
SAMPLES = 24
TEXT_COLOR = (255, 221, 0)  # amarelo: contraste com pele e fundos escuros de estúdio
FONT_CANDIDATES = [
    os.getenv("THUMB_FONT", ""),
    "C:/Windows/Fonts/impact.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
]


def _font(size: int):
    for path in FONT_CANDIDATES:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def _score_frame(frame, detector) -> tuple[float, float | None]:
    """(nota, centro X do rosto 0-1). Rosto grande e nítido vale mais."""
    h, w = frame.shape[:2]
    scale = DETECT_WIDTH / w if w > DETECT_WIDTH else 1.0
    small = cv2.resize(frame, None, fx=scale, fy=scale) if scale != 1.0 else frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    min_side = max(24, int(small.shape[0] * 0.08))
    faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6,
                                      minSize=(min_side, min_side))
    if len(faces) == 0:
        return np.log1p(sharp) * 0.1, None
    x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
    face = gray[y: y + fh, x: x + fw]
    face_sharp = float(cv2.Laplacian(face, cv2.CV_64F).var())
    area = fw * fh / (small.shape[0] * small.shape[1])
    return 1.0 + 8.0 * area + 0.15 * np.log1p(face_sharp), (x + fw / 2) / small.shape[1]


def pick_frame(source: Path, clips: list[dict], width: int, height: int):
    """Melhor frame (BGR) e o centro X do rosto, amostrando os clips do vídeo."""
    total = sum(c["out"] - c["in"] for c in clips)
    if total <= 0:
        raise ValueError("vídeo sem trechos para a thumbnail")
    targets = np.linspace(0, total, SAMPLES + 2)[1:-1]
    times, acc, k = [], 0.0, 0
    for c in clips:
        d = c["out"] - c["in"]
        while k < len(targets) and targets[k] <= acc + d:
            times.append(c["in"] + targets[k] - acc)
            k += 1
        acc += d
    read_frame, close = _frame_reader(source, width, height)
    detector = _detector()
    best = (-1.0, None, None)
    try:
        for t in times:
            frame = read_frame(float(t))
            if frame is None:
                continue
            score, cx = _score_frame(frame, detector)
            if score > best[0]:
                best = (score, frame, cx)
    finally:
        close()
    if best[1] is None:
        raise ValueError("não consegui ler frames do vídeo")
    return best[1], best[2]


def _crop_16_9(img: Image.Image, center_x: float | None) -> Image.Image:
    w, h = img.size
    target = SIZE[0] / SIZE[1]
    if w / h > target:
        cw = int(h * target)
        cx = (center_x if center_x is not None else 0.5) * w
        x = int(min(max(cx - cw / 2, 0), w - cw))
        img = img.crop((x, 0, x + cw, h))
    elif w / h < target:
        ch = int(w / target)
        y = int(min(max(0.35 * h - ch / 2, 0), h - ch))
        img = img.crop((0, y, w, y + ch))
    return img.resize(SIZE, Image.LANCZOS)


def _wrap(text: str, font, max_width: int, draw) -> list[str]:
    words, lines = text.split(), []
    for w in words:
        trial = f"{lines[-1]} {w}" if lines else w
        if lines and draw.textlength(trial, font=font) <= max_width:
            lines[-1] = trial
        else:
            lines.append(w)
    return lines


def compose(frame_bgr, center_x: float | None, text: str) -> Image.Image:
    img = Image.fromarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))
    img = _crop_16_9(img, center_x).convert("RGB")
    W, H = SIZE
    # gradiente escuro embaixo: o texto fica legível em qualquer fundo
    shade = np.zeros((H, W), dtype=np.uint8)
    ramp = np.clip((np.arange(H) - H * 0.45) / (H * 0.55), 0, 1) * 200
    shade[:] = ramp[:, None].astype(np.uint8)
    black = Image.new("RGB", SIZE, (0, 0, 0))
    img = Image.composite(black, img, Image.fromarray(shade))

    text = " ".join(text.split()).upper()
    if text:
        draw = ImageDraw.Draw(img)
        size = 150
        while size > 60:  # maior fonte que cabe em até 2 linhas
            font = _font(size)
            lines = _wrap(text, font, int(W * 0.9), draw)
            if len(lines) <= 2:
                break
            size -= 10
        font = _font(size)
        lines = _wrap(text, font, int(W * 0.9), draw)[:2]
        line_h = int(size * 1.08)
        y = H - 40 - line_h * len(lines)
        stroke = max(4, size // 14)
        for line in lines:
            x = (W - draw.textlength(line, font=font)) / 2
            draw.text((x, y), line, font=font, fill=TEXT_COLOR,
                      stroke_width=stroke, stroke_fill=(0, 0, 0))
            y += line_h
    return img


def make_thumbnail(source: Path, clips: list[dict], meta: dict, text: str, out_path: Path,
                   frame_at: float | None = None) -> Path:
    """Gera a thumbnail. frame_at (tempo do original) força o frame; senão escolhe sozinho."""
    if frame_at is not None:
        read_frame, close = _frame_reader(source, meta["width"], meta["height"])
        try:
            frame = read_frame(float(frame_at))
        finally:
            close()
        if frame is None:
            raise ValueError("não consegui ler o frame escolhido")
        _, cx = _score_frame(frame, _detector())
    else:
        frame, cx = pick_frame(source, clips, meta["width"], meta["height"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".tmp_{out_path.name}")
    compose(frame, cx, text).save(tmp, "JPEG", quality=90, optimize=True)
    tmp.replace(out_path)
    return out_path
