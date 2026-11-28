"""Nœud 2 : transcription (Whisper), analyse (intention/sentiment/priorité), préparation du prompt.

Flux nominal : le nœud 1 envoie l'audio ici -> transcription + analyse -> le prompt part
DIRECTEMENT au nœud 3, qui répond directement au nœud 1.
Secours : /fallback_generate génère la réponse ici avec un petit modèle Ollama.

Lancer : uvicorn core_node:app --host 0.0.0.0 --port 8001
"""
import json
import os
import threading
import time
from contextlib import contextmanager

import requests
from fastapi import BackgroundTasks, FastAPI, File, Form, UploadFile
from pydantic import BaseModel

import chatbot.support_context as sc
from chatbot.whisper_pipeline import analyze_message
from metrics import record, router
from nodelog import setup
from whisper_service import transcribe_audio

LLM_URL = os.getenv("LLM_URL", "").rstrip("/")  # nœud 3
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "llama3.1:8b")  # petit modèle de secours
SEND_TIMEOUT = float(os.getenv("SEND_TIMEOUT", "5"))

log = setup("NOEUD 2")
app = FastAPI()
app.include_router(router)

# --------------------------------------------------------------------------
# Interception de l'appel au LLM, sans modifier support_context.py.
# Mode "capture" : on récupère le prompt au lieu d'appeler un LLM.
# Mode "local"   : on appelle le petit modèle de secours de ce nœud.
# Mode "no_info" : on simule la réponse NO_INFO (pour journaliser la question).
# --------------------------------------------------------------------------
_tl = threading.local()
_orig_call_llm = sc.call_llm


def _dispatch(messages):
    mode = getattr(_tl, "mode", None)
    if mode == "capture":
        _tl.captured = messages
        return "OK"  # texte factice, jeté par l'appelant
    if mode == "local":
        import ollama

        r = ollama.chat(model=FALLBACK_MODEL, messages=messages)
        return r["message"]["content"].strip()
    if mode == "no_info":
        return "NO_INFO"
    return _orig_call_llm(messages)


sc.call_llm = _dispatch


@contextmanager
def _llm_mode(mode):
    _tl.mode, _tl.captured = mode, None
    try:
        yield _tl
    finally:
        _tl.mode = None


# --------------------------------------------------------------------------
def _clean(obj):
    return json.loads(
        json.dumps(obj, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def _post(url, payload):
    try:
        r = requests.post(url, json=payload, timeout=SEND_TIMEOUT)
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        log(f"envoi impossible vers {url} ({type(e).__name__})")
        return False


def _no_info_message():
    try:
        return sc.NO_INFO_MESSAGE.format(email=sc.DEFAULT_CONTACT_EMAIL)
    except Exception:
        return "Je n'ai pas cette information. Merci de contacter la boutique par email."


def _job(rid, reply_to, text, audio, ext, conv):
    tag = rid[:8]
    try:
        if audio is not None:
            t = time.perf_counter()
            text = transcribe_audio(audio, file_extension=ext)
            ms = (time.perf_counter() - t) * 1000
            record("transcribe", ms)
            log(f"requête {tag} : audio transcrit en {ms:.0f} ms")
        _post(f"{reply_to}/callback/status",
              {"request_id": rid, "stage": "transcribed", "text": text})

        t = time.perf_counter()
        analysis = analyze_message(text)  # intention, sentiment, priorité
        with _llm_mode("capture") as cap:
            bot, info = sc.generate_support_reply(
                text, conv, sentiment=analysis["sentiment"])
            messages = cap.captured
        analysis.update(info)
        analysis = _clean(analysis)
        ms = (time.perf_counter() - t) * 1000
        record("analyze", ms, forwarded=messages is not None)

        if messages is None:  # réponse fixe : pas besoin du nœud 3
            log(f"requête {tag} : réponse locale ({analysis.get('state')}) "
                f"en {ms:.0f} ms, envoyée au nœud 1")
            _post(f"{reply_to}/callback/result",
                  {"request_id": rid, "response": bot, "analysis": analysis,
                   "route": "node2_local"})
            return

        # Le nœud 1 démarre son chronomètre dès qu'il reçoit "forwarded".
        _post(f"{reply_to}/callback/status",
              {"request_id": rid, "stage": "forwarded", "analysis": analysis})
        sent = bool(LLM_URL) and _post(
            f"{LLM_URL}/generate",
            {"request_id": rid, "messages": messages, "reply_to": reply_to,
             "no_info_message": _no_info_message()})
        log(f"requête {tag} : analyse en {ms:.0f} ms, prompt "
            + ("envoyé au nœud 3" if sent else "NON envoyé (nœud 3 injoignable)"))
        if not sent:
            _post(f"{reply_to}/callback/status",
                  {"request_id": rid, "stage": "llm_unreachable"})
    except Exception as e:
        log(f"requête {tag} : erreur {type(e).__name__}")
        _post(f"{reply_to}/callback/status", {"request_id": rid, "stage": "node2_error"})


@app.get("/health")
def health():
    return {"status": "ok", "fallback_model": FALLBACK_MODEL}


@app.post("/process", status_code=202)
async def process(
    bg: BackgroundTasks,
    request_id: str = Form(...),
    reply_to: str = Form(...),
    conversation: str = Form("[]"),
    text: str = Form(""),
    file: UploadFile | None = File(None),
):
    audio, ext = None, ".wav"
    if file is not None:
        audio = await file.read()
        name = file.filename or "audio.wav"
        ext = ("." + name.rsplit(".", 1)[-1]) if "." in name else ".wav"
    bg.add_task(_job, request_id, reply_to.rstrip("/"), text, audio, ext,
                json.loads(conversation))
    return {"accepted": True}


# --------------------------------------------------------------------------
# Secours : le nœud 1 demande à ce nœud de faire le travail du nœud 3.
# --------------------------------------------------------------------------
class FallbackReq(BaseModel):
    request_id: str
    reply_to: str
    text: str
    conversation: list = []


def _fallback_job(req: FallbackReq):
    tag = req.request_id[:8]
    try:
        t = time.perf_counter()
        log(f"requête {tag} : bascule, génération locale avec {FALLBACK_MODEL}")
        analysis = analyze_message(req.text)
        with _llm_mode("local"):
            bot, info = sc.generate_support_reply(
                req.text, list(req.conversation), sentiment=analysis["sentiment"])
        analysis.update(info)
        ms = (time.perf_counter() - t) * 1000
        record("fallback_generate", ms)
        log(f"requête {tag} : réponse de secours générée en {ms:.0f} ms")
        _post(f"{req.reply_to.rstrip('/')}/callback/result",
              {"request_id": req.request_id, "response": bot,
               "analysis": _clean(analysis), "route": "failover_llm"})
    except Exception as e:
        log(f"requête {tag} : échec de la génération de secours ({type(e).__name__})")


@app.post("/fallback_generate", status_code=202)
def fallback_generate(req: FallbackReq, bg: BackgroundTasks):
    bg.add_task(_fallback_job, req)
    return {"accepted": True}


class UnansweredReq(BaseModel):
    text: str
    conversation: list = []


def _unanswered_job(req: UnansweredReq):
    try:
        with _llm_mode("no_info"):  # le code existant enregistre la question en base
            sc.generate_support_reply(req.text, list(req.conversation), sentiment=None)
        log("question sans réponse enregistrée")
    except Exception as e:
        log(f"enregistrement impossible ({type(e).__name__})")


@app.post("/log_unanswered", status_code=202)
def log_unanswered(req: UnansweredReq, bg: BackgroundTasks):
    bg.add_task(_unanswered_job, req)
    return {"accepted": True}
