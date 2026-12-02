"""Vídeo longo (16:9): planejamento (heurística e Claude), capítulos, thumbnail e render."""
import importlib
import json
import subprocess
import time
from types import SimpleNamespace

import anthropic
import numpy as np
import pytest
from PIL import Image

from app import config
from app.pipeline import longform, thumbnail
from app.pipeline.edit import clips_duration, main_clips, teaser_clips


def make_words(n_sentences=180, words_per=8, word_s=0.4, gap_s=0.7):
    """~15 min de fala: frases de 8 palavras, com pausas entre elas e algumas frases fortes."""
    words, t = [], 1.0
    for i in range(n_sentences):
        for k in range(words_per):
            text = "palavra"
            if i % 9 == 4 and k == 0:
                text = "Você"
            if i % 9 == 4 and k == 1:
                text = "nunca"
            if k == words_per - 1:
                text = "fim!" if i % 9 == 4 else "fim."
            words.append({"word": text, "start": round(t, 2), "end": round(t + word_s - 0.05, 2)})
            t += word_s
        t += gap_s
    return words


@pytest.fixture()
def long_cfg(monkeypatch):
    for k, v in {"LONG_MIN_S": 300, "LONG_MAX_S": 600, "LONG_TARGET_S": 480,
                 "LONG_PAUSE_CUT_S": 0.6, "LONG_COLD_OPEN_MIN_S": 6,
                 "LONG_COLD_OPEN_MAX_S": 30, "TITLES_ENGINE": "heuristic"}.items():
        monkeypatch.setattr(config, k, v)


def test_heuristic_plan_respects_duration_and_youtube_chapter_rules(long_cfg):
    words = make_words()
    plans = longform.plan_long_videos(words, [-20.0] * 3000, n=1)
    assert len(plans) == 1
    plan = plans[0]
    dur = longform.segments_duration(words, plan["segments"])
    assert 300 <= dur <= 600
    assert plan["source"] == "heuristic"
    assert [g["start"] for g in plan["segments"]] == sorted(g["start"] for g in plan["segments"])

    short = longform.build_long(9, plan, words, group=4)
    assert short["kind"] == "long" and short["format"] == "16:9" and short["group"] == 4
    assert not short["captions"]["enabled"] and not short["loop"]["enabled"]
    # abertura: um momento de dentro do vídeo, não o começo, com 6 a 30s
    cold = short["teaser"]
    assert cold["enabled"] and 6 <= clips_duration(cold["clips"]) <= 35
    assert cold["clips"][0]["in"] > short["clips"][0]["in"] + 20
    # capítulos: primeiro em 0:00, pelo menos 3, cada um com 10s ou mais
    marks = short["chapter_marks"]
    assert marks[0]["t"] == 0 and len(marks) >= 3
    assert all(b["t"] - a["t"] >= 10 for a, b in zip(marks, marks[1:]))
    assert short["duration"] == pytest.approx(clips_duration(teaser_clips(short)
                                                             + main_clips(short)))
    desc = longform.long_description(short, credit="Corte do Flow Podcast.")
    assert "00:00 " in desc and desc.rstrip().endswith("Corte do Flow Podcast.")
    assert "#shorts" not in desc


def test_short_source_does_not_make_long_video(long_cfg):
    assert longform.plan_long_videos(make_words(n_sentences=20), [], n=1) == []


def test_two_long_videos_do_not_overlap(long_cfg, monkeypatch):
    monkeypatch.setattr(config, "LONG_MAX_S", 420)
    words = make_words(n_sentences=260)
    plans = longform.plan_long_videos(words, [], n=2)
    assert len(plans) == 2
    assert plans[0]["segments"][-1]["end"] <= plans[1]["segments"][0]["start"]


# ---------------------------------------------------------------- Claude

class FakeClient:
    def __init__(self, payload=None, error=None):
        self.calls, self.payload, self.error = [], payload, error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        block = SimpleNamespace(type="text", text=json.dumps(self.payload))
        return SimpleNamespace(content=[block], stop_reason="end_turn", _request_id="req_x")


@pytest.fixture()
def with_claude(long_cfg, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(config, "TITLES_ENGINE", "auto")
    monkeypatch.setattr(config, "CLAUDE_MODEL", "claude-opus-5-5")

    def install(client):
        monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: client)
        return client
    return install


def test_claude_plan_is_validated_and_trimmed(with_claude):
    words = make_words()
    client = with_claude(FakeClient({"videos": [{
        "title": "  O dia em que   ele admitiu tudo  ",
        "thumb_text": "ele admitiu tudo de novo agora",
        "description": "Resumo do vídeo.",
        "why": "Tem revelação.",
        "score": 140,
        # dois trechos com um pulo no meio; o segundo vai além do máximo e é aparado
        "segments": [{"from": 10, "to": 40}, {"from": 50, "to": 170}],
        "cold_open": {"from": 76, "to": 77},
        "chapters": [{"at": 10, "title": "Começo"}, {"at": 30, "title": "Meio"},
                     {"at": 60, "title": "Virada"}, {"at": 45, "title": "Fora dos trechos"},
                     {"at": 90, "title": "Fim"}],
    }]}))
    plans = longform.plan_long_videos(words, [], context="Flow Podcast", n=1)
    assert len(plans) == 1
    plan = plans[0]
    assert plan["source"] == "llm" and plan["score"] == 100
    assert plan["title"] == "O dia em que ele admitiu tudo"
    assert plan["thumb_text"] == "ELE ADMITIU TUDO DE"
    assert longform.segments_duration(words, plan["segments"]) <= 600
    assert len(plan["segments"]) == 2
    assert [c["title"] for c in plan["chapters"]] == ["Começo", "Meio", "Virada", "Fim"]
    assert plan["cold_open"] is not None

    call = client.calls[0]
    assert call["output_config"]["format"]["type"] == "json_schema"
    prompt = call["messages"][0]["content"]
    assert "Flow Podcast" in prompt and "[0] 00:01" in prompt


def test_claude_failure_falls_back_to_heuristic(with_claude):
    import httpx
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api"))
    with_claude(FakeClient(error=err))
    plans = longform.plan_long_videos(make_words(), [], n=1)
    assert plans and plans[0]["source"] == "heuristic"


def test_claude_too_short_plan_falls_back(with_claude):
    with_claude(FakeClient({"videos": [{
        "title": "Curto", "thumb_text": "X", "description": "", "why": "", "score": 50,
        "segments": [{"from": 0, "to": 5}], "cold_open": {"from": -1, "to": -1},
        "chapters": []}]}))
    plans = longform.plan_long_videos(make_words(), [], n=1)
    assert plans[0]["source"] == "heuristic"


# ---------------------------------------------------------------- thumbnail

def test_thumbnail_compose_size_and_text_area():
    frame = np.full((1080, 1920, 3), 200, dtype=np.uint8)
    img = thumbnail.compose(frame, 0.3, "ele admitiu tudo")
    assert img.size == (1280, 720)
    # parte de baixo escurecida e com texto amarelo
    bottom = np.asarray(img)[600:700]
    assert bottom.mean() < np.asarray(img)[:100].mean()
    yellow = (bottom[..., 0] > 200) & (bottom[..., 1] > 180) & (bottom[..., 2] < 80)
    assert yellow.sum() > 500


# ---------------------------------------------------------------- ponta a ponta

@pytest.fixture()
def client(tmp_path, monkeypatch):
    duration = 75
    video = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", f"testsrc2=s=1280x720:r=30:d={duration}",
                    "-f", "lavfi", "-i", f"sine=f=220:d={duration}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
                    str(video)], check=True)
    words, t = [], 0.5
    while t < duration - 1:
        words.append({"word": "palavra." if len(words) % 8 == 7 else "palavra",
                      "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.4 if len(words) % 8 else 1.0  # pausa de 0,7s entre frases: vira corte
    (tmp_path / "words.json").write_text(json.dumps(words))
    for k, v in {"DATA_DIR": tmp_path / "data", "TRANSCRIBER": "sidecar",
                 "SIDECAR_WORDS": tmp_path / "words.json", "API_KEY": "k",
                 "X264_PRESET": "ultrafast", "FORMATS": "9:16", "MAX_SHORTS": "1",
                 "SHORT_MIN_S": "10", "SHORT_TARGET_S": "15", "SHORT_MAX_S": "20",
                 "LONG_MIN_S": "25", "LONG_TARGET_S": "35", "LONG_MAX_S": "45",
                 "LONG_MAX_PER_VIDEO": "1", "LONG_COLD_OPEN_MIN_S": "2",
                 "LONG_COLD_OPEN_MAX_S": "6", "TITLES_ENGINE": "heuristic",
                 "PUBLISH_SLOTS": "12:00,18:00,21:00", "PUBLISH_LONG_SLOTS": "19:30"}.items():
        monkeypatch.setenv(k, str(v))
    from app import jobs, main, store
    from app.pipeline import render
    from app.publish import queue as q, routes, youtube
    for mod in (config, store, q, youtube, jobs, routes, main):
        importlib.reload(mod)
    monkeypatch.setattr(render, "LONG_CHUNK_CLIPS", 3)  # força vários pedaços + concat

    from fastapi.testclient import TestClient
    with TestClient(main.app, headers={"X-API-Key": "k"}) as c:
        with open(video, "rb") as f:
            vid = c.post("/videos", files={"file": ("Flow_ep_1.mp4", f, "video/mp4")}).json()["id"]
        end = time.time() + 600
        while time.time() < end:
            v = c.get(f"/videos/{vid}").json()
            if v["status"] == "error":
                pytest.fail(v["error"])
            if v["status"] == "ready" and v["shorts"] and all(
                    s["render"]["status"] in ("done", "error") for s in v["shorts"]):
                break
            time.sleep(0.5)
        c.vid, c.video = vid, v
        yield c


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=duration:stream=width,height,codec_type", "-of", "json",
                          str(path)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_long_video_end_to_end(client, tmp_path):
    longs = [s for s in client.video["shorts"] if s.get("kind") == "long"]
    assert len(longs) == 1, [s.get("kind") for s in client.video["shorts"]]
    lv = longs[0]
    assert lv["render"]["status"] == "done", lv["render"].get("error")
    assert lv["render"]["thumbnail"]

    mp4 = tmp_path / "long.mp4"
    resp = client.get(f"/videos/{client.vid}/shorts/{lv['id']}/video")
    assert resp.status_code == 200 and "video_longo_" in resp.headers["content-disposition"]
    mp4.write_bytes(resp.content)
    info = probe(mp4)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1920, 1080)
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert float(info["format"]["duration"]) == pytest.approx(lv["duration"], abs=1.0)

    jpg = tmp_path / "thumb.jpg"
    jpg.write_bytes(client.get(f"/videos/{client.vid}/shorts/{lv['id']}/thumbnail").content)
    assert Image.open(jpg).size == (1280, 720)

    # editar texto da thumbnail não renderiza o vídeo de novo
    version = lv["render"]["version"]
    r = client.patch(f"/videos/{client.vid}/shorts/{lv['id']}",
                     json={"thumb_text": "olha isso", "description": "Novo resumo"})
    assert r.status_code == 200 and r.json()["thumb_text"] == "OLHA ISSO"
    end = time.time() + 60
    while time.time() < end:
        s = client.get(f"/videos/{client.vid}").json()["shorts"]
        cur = next(x for x in s if x["id"] == lv["id"])
        if cur["render"]["thumbnail"] != lv["render"]["thumbnail"]:
            break
        time.sleep(0.3)
    assert cur["render"]["thumbnail"] != lv["render"]["thumbnail"]
    assert cur["render"]["version"] == version
    # ajuste de início/fim é dos shorts
    assert client.patch(f"/videos/{client.vid}/shorts/{lv['id']}",
                        json={"start": 1, "end": 30}).status_code == 422


def test_long_and_shorts_get_different_slots(client):
    s = client.get("/publish/settings").json()
    assert s["long_slots"] == ["19:30"] and len(s["next_long_slots"]) == 2
    assert client.put("/publish/settings", json={"long_slots": ["18:00"]}).status_code == 422
    items = client.post("/publish/queue", json={"video_id": client.vid,
                                                "short_ids": [x["id"] for x in client.video["shorts"]
                                                              if x["render"]["status"] == "done"]}
                        ).json()
    from datetime import datetime
    from zoneinfo import ZoneInfo
    local = {i["kind"]: datetime.fromisoformat(i["slot_at"].replace("Z", "+00:00"))
             .astimezone(ZoneInfo("America/Sao_Paulo")).strftime("%H:%M") for i in items}
    assert local["long"] == "19:30" and local["short"] in {"12:00", "18:00", "21:00"}
    long_item = next(i for i in items if i["kind"] == "long")
    assert "#shorts" not in long_item["description"]
    assert client.get("/publish/settings").json()["long_slots"] == ["19:30"]
    # com formato 16:9, agenda todos os longos prontos do vídeo
    assert client.post("/publish/queue", json={"video_id": client.vid,
                                               "format": "16:9"}).status_code == 422  # já na fila
