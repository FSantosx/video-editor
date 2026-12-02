"""Vídeo longo (16:9, 5 a 10 min): o "Editor" do fluxo de agentes.

Do vídeo-fonte (ex.: um episódio de podcast de 2h), monta até LONG_MAX_PER_VIDEO vídeos
longos, cada um com:

- trechos em ordem cronológica, formando uma história com começo, meio e fim (pula
  digressões, patrocínio, bastidor e leitura de comentários);
- abertura forte (cold open): 6 a 30s do melhor momento, antes do começo;
- capítulos (aparecem na barra do YouTube quando a descrição traz 00:00, 01:23...);
- título, descrição e texto curto para a thumbnail.

Com ANTHROPIC_API_KEY, o Claude lê a transcrição inteira (frases numeradas) e escolhe tudo
isso numa chamada, com saída JSON estruturada. Sem chave, ou se a API falhar, uma heurística
pega o melhor bloco contínuo e divide os capítulos pelas pausas maiores.

O resultado vira um "short" com kind="long" e format="16:9": usa o mesmo JSON de edição,
render, agenda e telas dos cortes curtos. Os tempos dos capítulos ficam no tempo do original
(chapters[].at); chapter_marks() converte para o tempo do vídeo final.
"""
import json
import logging

import numpy as np

from .. import config
from .edit import EDGE_PAD_S, build_clips, clips_duration, main_clips, teaser_clips, words_in
from .select import make_title, score_sentences, speech_duration
from .teaser import _cut_offset
from .titles import FALLBACK_MODELS, _fit, heuristic_hook, llm_available

log = logging.getLogger("longform")

TITLE_MAX_CHARS = 90
THUMB_MAX_WORDS = 4
THUMB_MAX_CHARS = 28
DESCRIPTION_MAX_CHARS = 1200
CHAPTER_MIN_S = 10  # regra do YouTube: cada capítulo com pelo menos 10s
CHAPTERS_MIN = 3    # e pelo menos 3 capítulos, o primeiro em 00:00
CHAPTER_TITLE_MAX = 60
MAX_SENTENCES_FOR_LLM = 8000

SYSTEM = """Você é editor-chefe de um canal de cortes LONGOS no YouTube (vídeos de 5 a 10 minutos), \
em português do Brasil. A partir da transcrição de um episódio (frases numeradas, com o tempo de \
cada uma), você monta vídeos que seguram a audiência do começo ao fim.

Para cada vídeo:
- segments: intervalos de frases (from/to, inclusive) em ordem cronológica. Juntos, formam UMA \
história com um tema central, com começo (contexto), meio (desenvolvimento) e fim (conclusão ou \
virada). Pule o que dispersa: digressões, patrocínio e propaganda, bastidor ("ajusta o microfone"), \
leitura de super chat, intervalos e repetições. Cada intervalo começa e termina em frase completa.
- cold_open: 1 a 3 frases seguidas (from/to), de 6 a 30 segundos, com o momento mais forte do \
próprio vídeo (revelação, frase polêmica, punchline). Vai no começo, antes do contexto, para \
prender quem chegou. Use from=-1 e to=-1 se não houver um bom momento.
- chapters: 3 a 8 capítulos; "at" é o número da frase onde o capítulo começa (deve estar dentro \
de um segment). O primeiro começa na primeira frase do primeiro segment. Títulos curtos e \
específicos (até 6 palavras), sem numeração.
- title: título do vídeo, até 70 caracteres, específico (quem, o quê) e com curiosidade. Sem caixa \
alta inteira, sem emojis, sem hashtags, sem prometer o que o vídeo não entrega.
- thumb_text: 2 a 4 palavras fortes para a thumbnail, em maiúsculas (ex.: "ELE ADMITIU TUDO").
- description: 2 ou 3 frases que resumem o vídeo e dão vontade de assistir, sem hashtags.
- score: de 0 a 100, o potencial do vídeo de reter e viralizar.
- why: uma frase explicando por que esse recorte segura a atenção.

Seja fiel ao que é dito: não invente fatos, números ou nomes que não estejam na transcrição ou \
no contexto. Use o nome de quem fala quando o contexto disser. Vídeos diferentes não podem \
repetir trechos."""

SPAN = {"type": "object", "properties": {"from": {"type": "integer"}, "to": {"type": "integer"}},
        "required": ["from", "to"], "additionalProperties": False}
SCHEMA = {
    "type": "object",
    "properties": {
        "videos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "thumb_text": {"type": "string"},
                    "description": {"type": "string"},
                    "why": {"type": "string"},
                    "score": {"type": "integer"},
                    "segments": {"type": "array", "items": SPAN},
                    "cold_open": SPAN,
                    "chapters": {
                        "type": "array",
                        "items": {"type": "object",
                                  "properties": {"at": {"type": "integer"},
                                                 "title": {"type": "string"}},
                                  "required": ["at", "title"], "additionalProperties": False},
                    },
                },
                "required": ["title", "thumb_text", "description", "why", "score", "segments",
                             "cold_open", "chapters"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["videos"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------- utilidades

def _sent_dur(words: list[dict], s: dict) -> float:
    return speech_duration(words[s["word_idx"][0]: s["word_idx"][1]], config.LONG_PAUSE_CUT_S)


def segments_duration(words: list[dict], segments: list[dict]) -> float:
    """Duração depois de cortar as pausas longas (o que o render vai gerar)."""
    return sum(speech_duration(words_in(words, g["start"], g["end"]), config.LONG_PAUSE_CUT_S)
               for g in segments)


def fmt_ts(seconds: float) -> str:
    t = int(seconds)
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _thumb_text(text: str) -> str:
    """Até 4 palavras inteiras e 28 caracteres, sem reticências (thumbnail não corta palavra)."""
    words = " ".join(text.replace("\n", " ").split()).strip("\"“” …").upper().split()
    words = [w.rstrip("…") for w in words[:THUMB_MAX_WORDS]]
    while len(words) > 1 and len(" ".join(words)) > THUMB_MAX_CHARS:
        words.pop()
    return " ".join(words)[:THUMB_MAX_CHARS]


def _spans_to_segments(spans: list[tuple[int, int]], sentences: list[dict]) -> list[dict]:
    """Intervalos de frases -> trechos do original, ordenados e sem sobreposição."""
    n = len(sentences)
    clean = sorted((max(0, a), min(n - 1, b)) for a, b in spans if b >= a and a < n and b >= 0)
    merged: list[list[int]] = []
    for a, b in clean:
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [{"start": sentences[a]["start"], "end": sentences[b]["end"], "first": a, "last": b}
            for a, b in merged]


def _trim_to_max(segments: list[dict], sentences: list[dict], words: list[dict],
                 max_s: float) -> list[dict]:
    """Tira frases do fim até caber em max_s (o fim de um vídeo longo pesa menos que o começo)."""
    segs = [dict(g) for g in segments]
    while segs and segments_duration(words, segs) > max_s:
        last = segs[-1]
        if last["last"] > last["first"]:
            last["last"] -= 1
            last["end"] = sentences[last["last"]]["end"]
        else:
            segs.pop()
    return segs


def _cold_open_span(sentences: list[dict], words: list[dict], a: int, b: int,
                    segments: list[dict]) -> dict | None:
    if a < 0 or b < a or b >= len(sentences):
        return None
    start, end = sentences[a]["start"], sentences[b]["end"]
    dur = speech_duration(words_in(words, start, end), config.LONG_PAUSE_CUT_S)
    if not config.LONG_COLD_OPEN_MIN_S <= dur <= config.LONG_COLD_OPEN_MAX_S + 5:
        return None
    # Repetir os primeiros segundos não é abertura: tem que vir depois do começo
    if segments and start < segments[0]["start"] + 20:
        return None
    return {"start": start, "end": end,
            "text": " ".join(sentences[k]["text"] for k in range(a, b + 1))}


def _chapters_from(ats: list[tuple[int, str]], sentences: list[dict],
                   segments: list[dict]) -> list[dict]:
    inside = []
    for at, title in ats:
        if not 0 <= at < len(sentences):
            continue
        t = sentences[at]["start"]
        if any(g["start"] - 0.01 <= t <= g["end"] for g in segments):
            title = _fit(" ".join(title.split()).strip("\"“” "), CHAPTER_TITLE_MAX)
            if title:
                inside.append({"at": round(t, 3), "title": title})
    inside.sort(key=lambda c: c["at"])
    if inside:
        inside[0]["at"] = round(segments[0]["start"], 3)  # o primeiro sempre no começo
    out = []
    for c in inside:
        if not out or c["at"] > out[-1]["at"]:
            out.append(c)
    return out


# ---------------------------------------------------------------- Claude

def _build_prompt(sentences: list[dict], context: str | None, n: int) -> str:
    lines = []
    if context:
        lines.append(f"Contexto do episódio: {context}\n")
    lines.append(
        f"Monte até {n} vídeo(s) longo(s), cada um com {config.LONG_MIN_S / 60:.0f} a "
        f"{config.LONG_MAX_S / 60:.0f} minutos de fala (alvo: {config.LONG_TARGET_S / 60:.0f} min). "
        "As pausas longas serão cortadas na edição, então conte o tempo pela fala. "
        "Se o episódio não render um vídeo bom, devolva menos vídeos (ou nenhum).\n")
    lines.append("<transcricao>")
    for i, s in enumerate(sentences[:MAX_SENTENCES_FOR_LLM]):
        lines.append(f"[{i}] {fmt_ts(s['start'])} {s['text']}")
    lines.append("</transcricao>")
    return "\n".join(lines)


def _llm_plans(sentences: list[dict], words: list[dict], context: str | None,
               n: int) -> list[dict]:
    import anthropic

    client = anthropic.Anthropic(timeout=300.0, max_retries=2)
    extra = {}
    if config.CLAUDE_MODEL in FALLBACK_MODELS:
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    response = client.beta.messages.create(
        model=config.CLAUDE_MODEL,
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": _build_prompt(sentences, context, n)}],
        output_config={"effort": config.CLAUDE_EFFORT,
                       "format": {"type": "json_schema", "schema": SCHEMA}},
        **extra,
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"resposta incompleta (stop_reason={response.stop_reason})")
    text = next(b.text for b in response.content if b.type == "text")
    plans = []
    for v in json.loads(text)["videos"][:n]:
        plan = _plan_from_llm(v, sentences, words)
        if plan:
            plans.append(plan)
    log.info("vídeos longos planejados pelo %s: %d (request %s)", config.CLAUDE_MODEL,
             len(plans), response._request_id)
    return plans


def _plan_from_llm(v: dict, sentences: list[dict], words: list[dict]) -> dict | None:
    segments = _spans_to_segments([(s["from"], s["to"]) for s in v["segments"]], sentences)
    segments = _trim_to_max(segments, sentences, words, config.LONG_MAX_S)
    duration = segments_duration(words, segments)
    if not segments or duration < 0.8 * config.LONG_MIN_S:
        log.warning("plano do Claude descartado: %.0fs de fala (mínimo %.0fs)",
                    duration, config.LONG_MIN_S)
        return None
    title = _fit(" ".join(v["title"].split()).strip("\"“” "), TITLE_MAX_CHARS)
    return {
        "segments": [{"start": g["start"], "end": g["end"]} for g in segments],
        "cold_open": _cold_open_span(sentences, words, v["cold_open"]["from"],
                                     v["cold_open"]["to"], segments),
        "chapters": _chapters_from([(c["at"], c["title"]) for c in v["chapters"]],
                                   sentences, segments),
        "title": title or make_title(sentences[segments[0]["first"]]["text"], 12),
        "thumb_text": _thumb_text(v["thumb_text"]),
        "description": " ".join(v["description"].split())[:DESCRIPTION_MAX_CHARS],
        "why": " ".join(v["why"].split()),
        "score": int(np.clip(v["score"], 0, 100)),
        "source": "llm",
        "text": " ".join(sentences[k]["text"] for g in segments
                         for k in range(g["first"], g["last"] + 1)),
    }


# ---------------------------------------------------------------- heurística

def _heuristic_plans(words: list[dict], energy: list[float], sentences, feats, scores,
                     n: int) -> list[dict]:
    durs = [_sent_dur(words, s) for s in sentences]
    windows = []
    for i in range(len(sentences)):
        if feats[i]["filler"]:
            continue  # nunca abrir com "bom, então..."
        dur, kept, total = 0.0, [], 0.0
        for j in range(i, len(sentences)):
            if not feats[j]["filler"]:
                dur += durs[j] + (config.LONG_PAUSE_CUT_S if kept else 0.0)
                kept.append(j)
                total += scores[j]
            if dur > config.LONG_MAX_S:
                break
            if dur < config.LONG_MIN_S or not kept or j != kept[-1]:
                continue
            body = total / len(kept)
            ending = 0.5 if feats[j]["complete"] else -0.5
            closeness = -abs(dur - config.LONG_TARGET_S) / config.LONG_MAX_S
            windows.append((body + ending + closeness, i, j, list(kept)))
    windows.sort(key=lambda w: w[0], reverse=True)
    chosen = []
    for w in windows:
        if all(w[2] < c[1] or w[1] > c[2] for c in chosen):
            chosen.append(w)
        if len(chosen) >= n:
            break
    raws = [w[0] for w in windows]
    lo, hi = (min(raws), max(raws)) if raws else (0, 0)

    plans = []
    for raw, i, j, kept in sorted(chosen, key=lambda w: w[1]):
        spans, run = [], [kept[0], kept[0]]
        for k in kept[1:]:
            if k == run[1] + 1:
                run[1] = k
            else:
                spans.append(tuple(run))
                run = [k, k]
        spans.append(tuple(run))
        segments = _spans_to_segments(spans, sentences)
        cold = _heuristic_cold_open(words, sentences, scores, kept, segments)
        best = max(kept, key=lambda k: scores[k])
        plans.append({
            "segments": [{"start": g["start"], "end": g["end"]} for g in segments],
            "cold_open": cold,
            "chapters": _heuristic_chapters(sentences, kept, durs, segments),
            "title": _fit(make_title(sentences[best]["text"], 12), TITLE_MAX_CHARS),
            "thumb_text": _thumb_text(heuristic_hook(sentences[best]["text"])),
            "description": _fit(" ".join(sentences[k]["text"] for k in kept[:3]),
                                DESCRIPTION_MAX_CHARS),
            "why": "",
            "score": int(round(100 * (raw - lo) / (hi - lo))) if hi > lo else 50,
            "source": "heuristic",
            "text": " ".join(sentences[k]["text"] for k in kept),
        })
    return plans


def _heuristic_cold_open(words, sentences, scores, kept, segments) -> dict | None:
    best, best_score = None, -1e9
    skip = max(1, len(kept) // 10)  # não usa o começo: ele já vai aparecer em seguida
    for pos in range(skip, len(kept)):
        a = kept[pos]
        for m in range(3):
            if pos + m >= len(kept) or kept[pos + m] != a + m:
                break
            span = _cold_open_span(sentences, words, a, a + m, segments)
            if span is None:
                continue
            score = float(np.mean(scores[a: a + m + 1]))
            if score > best_score:
                best, best_score = span, score
    return best


def _heuristic_chapters(sentences, kept, durs, segments) -> list[dict]:
    total = sum(durs[k] for k in kept)
    n = int(np.clip(round(total / 120), CHAPTERS_MIN, 6))  # ~1 capítulo a cada 2 min
    gaps = {k: sentences[k]["start"] - sentences[k - 1]["end"] if k else 0.0 for k in kept}
    ats, acc, target = [kept[0]], 0.0, total / n
    for pos, k in enumerate(kept):
        if len(ats) >= n:
            break
        acc += durs[k]
        if acc >= target * len(ats):
            # entre as próximas frases, começa o capítulo na que vem depois da maior pausa
            window = kept[pos + 1: pos + 6]
            if window:
                ats.append(max(window, key=lambda x: gaps[x]))
    ats = sorted(set(ats))
    return _chapters_from([(k, make_title(sentences[k]["text"], 6)) for k in ats],
                          sentences, segments)


# ---------------------------------------------------------------- entrada

def plan_long_videos(words: list[dict], energy: list[float], context: str | None = None,
                     n: int | None = None) -> list[dict]:
    """Planos de vídeos longos (tempos do original). Lista vazia se o vídeo-fonte for curto."""
    n = n or config.LONG_MAX_PER_VIDEO
    if not words or speech_duration(words, config.LONG_PAUSE_CUT_S) < config.LONG_MIN_S:
        return []
    sentences, feats, scores, _ = score_sentences(words, energy)
    if llm_available():
        import anthropic

        try:
            plans = _llm_plans(sentences, words, context, n)
            if plans:
                return plans
            log.warning("o Claude não montou nenhum vídeo longo; usando a heurística")
        except anthropic.APIError as exc:
            log.warning("API do Claude falhou no vídeo longo (%s); usando a heurística", exc)
        except (RuntimeError, ValueError, KeyError, StopIteration) as exc:
            log.warning("resposta inesperada do Claude no vídeo longo (%s); usando a heurística",
                        exc)
    return _heuristic_plans(words, energy, sentences, feats, scores, n)


def build_long(idx: int, plan: dict, words: list[dict], group: int) -> dict:
    """JSON de edição do vídeo longo (mesmo formato dos shorts, com kind="long")."""
    clips = []
    for seg in plan["segments"]:
        clips += build_clips(words_in(words, seg["start"], seg["end"]),
                             pause_cut=config.LONG_PAUSE_CUT_S)
    cold = plan.get("cold_open")
    teaser = {"enabled": False, "clips": [], "text": ""}
    if cold:
        teaser = {"enabled": True, "text": cold["text"],
                  "clips": build_clips(words_in(words, cold["start"], cold["end"]),
                                       pause_cut=config.LONG_PAUSE_CUT_S)}
    short = {
        "id": idx,
        "group": group,
        "kind": "long",
        "format": "16:9",
        "title": plan["title"],
        "hook": "",
        "thumb_text": plan["thumb_text"],
        "description": plan["description"],
        "why": plan.get("why", ""),
        "titles_source": plan["source"],
        "score": plan["score"],
        "text": plan["text"],
        "window": {"start": plan["segments"][0]["start"], "end": plan["segments"][-1]["end"]},
        "segments": plan["segments"],
        "chapters": plan["chapters"],
        "clips": clips,
        "duration": clips_duration(clips),
        "reframe": {"mode": "auto", "centers": []},
        "captions": {"enabled": False},
        "title_overlay": {"enabled": False, "seconds": 3.0},
        "cta": {"enabled": False, "text": config.CTA_TEXT},
        "teaser": teaser,
        "zoom": {"enabled": config.ZOOM_ENABLED},
        "loop": {"enabled": False},
        "render": {"status": "pending", "file": None, "error": None, "version": 0},
    }
    return refresh_long(short)


def chapter_marks(short: dict) -> list[dict]:
    """Capítulos no tempo do vídeo final. Vazio se não cumprir as regras do YouTube
    (primeiro em 00:00, pelo menos 3, cada um com 10s ou mais)."""
    chapters = short.get("chapters") or []
    if len(chapters) < CHAPTERS_MIN:
        return []
    teaser = clips_duration(teaser_clips(short))
    main = main_clips(short)
    marks = []
    for i, c in enumerate(chapters):
        t = 0.0 if i == 0 else teaser + _cut_offset(c["at"] + EDGE_PAD_S, main)
        if marks and t - marks[-1]["t"] < CHAPTER_MIN_S:
            continue
        marks.append({"t": round(t, 1), "title": c["title"]})
    if marks and short["duration"] - marks[-1]["t"] < CHAPTER_MIN_S:
        marks.pop()
    return marks if len(marks) >= CHAPTERS_MIN else []


def refresh_long(short: dict) -> dict:
    short["duration"] = clips_duration(teaser_clips(short) + main_clips(short))
    short["chapter_marks"] = chapter_marks(short)
    return short


def long_description(short: dict, credit: str | None = None) -> str:
    """Descrição para o YouTube: resumo + capítulos + crédito da fonte + hashtags."""
    parts = [short.get("description", "").strip()]
    marks = short.get("chapter_marks") or chapter_marks(short)
    if marks:
        parts.append("\n".join(f"{fmt_ts(m['t'])} {m['title']}" for m in marks))
    credit = config.SOURCE_CREDIT if credit is None else credit
    if credit.strip():
        parts.append(credit.strip())
    if config.PUBLISH_LONG_HASHTAGS.strip():
        parts.append(config.PUBLISH_LONG_HASHTAGS.strip())
    return "\n\n".join(p for p in parts if p)
