"""Nœud 3 : génération de la réponse (Ollama), envoyée DIRECTEMENT au nœud 1.
Secours : /fallback_process transcrit avec un petit Whisper si le nœud 2 est en panne.

Lancer : uvicorn llm_node:app --host 0.0.0.0 --port 8002
"""
import io
import json
import os
import re
import threading
import time

import ollama
import requests
from fastapi import BackgroundTasks, FastAPI, File, Form, UploadFile
from pydantic import BaseModel

from metrics import record, router
from nodelog import setup

LLM_MODEL = os.getenv("LLM_MODEL", "llama3.2:3b")  # doit exister dans `ollama list`
WHISPER_FALLBACK = os.getenv("WHISPER_FALLBACK_MODEL", "tiny")
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "boutique@example.tn")
SEND_TIMEOUT = float(os.getenv("SEND_TIMEOUT", "5"))
NO_INFO_RE = re.compile(r"\bNO_INFO\b")

log = setup("NOEUD 3")
app = FastAPI()
app.include_router(router)


def _chat(messages):
    r = ollama.chat(model=LLM_MODEL, messages=messages, keep_alive="30m")
    return r["message"]["content"].strip()


def _post(url, payload):
    try:
        r = requests.post(url, json=payload, timeout=SEND_TIMEOUT)
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        log(f"envoi impossible vers {url} ({type(e).__name__})")
        return False


@app.get("/health")
def health():
    return {"status": "ok", "model": LLM_MODEL}


# --------------------------------------------------------------------------
# Flux nominal : le prompt arrive du nœud 2, la réponse part au nœud 1.
# --------------------------------------------------------------------------
class GenReq(BaseModel):
    request_id: str
    messages: list
    reply_to: str
    no_info_message: str = ""


def _generate_job(req: GenReq):
    tag, reply_to = req.request_id[:8], req.reply_to.rstrip("/")
    try:
        t = time.perf_counter()
        text = _chat(req.messages)
        ms = (time.perf_counter() - t) * 1000
    except Exception as e:
        log(f"requête {tag} : échec du modèle ({type(e).__name__})")
        _post(f"{reply_to}/callback/status",
              {"request_id": req.request_id, "stage": "llm_unreachable"})
        return
    no_info = bool(NO_INFO_RE.search(text))
    if no_info:
        text = req.no_info_message or "Merci de contacter la boutique par email."
    record("generate", ms)  # durée seulement, jamais le contenu
    log(f"requête {tag} : réponse générée en {ms:.0f} ms, envoyée au nœud 1")
    _post(f"{reply_to}/callback/result",
          {"request_id": req.request_id, "response": text, "route": "nominal",
           "no_info": no_info})


@app.post("/generate", status_code=202)
def generate(req: GenReq, bg: BackgroundTasks):
    bg.add_task(_generate_job, req)
    return {"accepted": True}


# Ancien point d'entrée synchrone, utile pour tester le modèle seul.
class LlmReq(BaseModel):
    messages: list


@app.post("/llm")
def llm(req: LlmReq):
    return {"content": _chat(req.messages)}


# --------------------------------------------------------------------------
# Secours : le nœud 2 ne répond plus, ce nœud transcrit et répond lui-même.
# Il n'a pas la base de commandes : la réponse est volontairement limitée.
# --------------------------------------------------------------------------
_whisper = None
_whisper_lock = threading.Lock()


def _get_whisper():
    global _whisper
    with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel

            log(f"chargement du Whisper de secours ({WHISPER_FALLBACK})")
            _whisper = WhisperModel(WHISPER_FALLBACK, device="cpu", compute_type="int8")
        return _whisper


def _degraded_messages(text, conv):
    system = (
        "You are the customer-support assistant of an online store. The order "
        "database is temporarily unavailable. Answer greetings and general questions "
        "briefly. For anything about a specific order, refund, delivery or account, "
        "say that you cannot access order data right now and ask the customer to try "
        f"again in a few minutes or to contact {CONTACT_EMAIL}. Never invent order "
        "information. Be concise and friendly."
    )
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in conv[-6:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and "content" in m
    ]
    return [{"role": "system", "content": system}, *history,
            {"role": "user", "content": text}]


def _fallback_job(rid, reply_to, text, audio, conv):
    tag = rid[:8]
    try:
        log(f"requête {tag} : bascule, ce nœud assure la transcription et la réponse")
        if audio is not None:
            t = time.perf_counter()
            segments, _ = _get_whisper().transcribe(io.BytesIO(audio), beam_size=1)
            text = " ".join(s.text.strip() for s in segments).strip()
            ms = (time.perf_counter() - t) * 1000
            record("fallback_transcribe", ms)
            log(f"requête {tag} : audio transcrit en {ms:.0f} ms")
        _post(f"{reply_to}/callback/status",
              {"request_id": rid, "stage": "transcribed", "text": text})
        t = time.perf_counter()
        answer = _chat(_degraded_messages(text, conv))
        record("generate", (time.perf_counter() - t) * 1000)
        log(f"requête {tag} : réponse dégradée envoyée au nœud 1")
        _post(f"{reply_to}/callback/result",
              {"request_id": rid, "response": answer, "route": "failover_stt",
               "degraded": True, "analysis": {"state": "degraded"}})
    except Exception as e:
        log(f"requête {tag} : échec du mode de secours ({type(e).__name__})")


@app.post("/fallback_process", status_code=202)
async def fallback_process(
    bg: BackgroundTasks,
    request_id: str = Form(...),
    reply_to: str = Form(...),
    conversation: str = Form("[]"),
    text: str = Form(""),
    file: UploadFile | None = File(None),
):
    audio = await file.read() if file is not None else None
    bg.add_task(_fallback_job, request_id, reply_to.rstrip("/"), text, audio,
                json.loads(conversation))
    return {"accepted": True}
