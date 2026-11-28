"""Nœud 1 : passerelle. File FIFO, timeouts, bascule (failover) et réception des réponses.

Flux nominal : audio -> nœud 2 (transcription + analyse) -> nœud 3 (réponse) -> ce nœud.
Les nœuds 2 et 3 renvoient leurs résultats ici via /callback/status et /callback/result.

Variables : CORE_URL, LLM_URL, GATEWAY_PUBLIC_URL (adresse de CE nœud vue par les autres,
ex. http://IP_N1:8003), MAX_CONCURRENT, MAX_QUEUE, NODE2_TIMEOUT, NODE3_TIMEOUT,
FALLBACK_TIMEOUT.
Lancer : uvicorn gateway_node:app --host 0.0.0.0 --port 8003
"""
import json
import os
import queue
import threading
import time
import uuid

import requests
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from metrics import record, router
from nodelog import setup

CORE_URL = os.getenv("CORE_URL", "").rstrip("/")  # nœud 2
LLM_URL = os.getenv("LLM_URL", "").rstrip("/")  # nœud 3
PUBLIC_URL = os.getenv("GATEWAY_PUBLIC_URL", "").rstrip("/")
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "2"))  # requêtes traitées en même temps
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "10"))  # taille max de la file d'attente
NODE2_TIMEOUT = float(os.getenv("NODE2_TIMEOUT", "45"))  # transcription + analyse
NODE3_TIMEOUT = float(os.getenv("NODE3_TIMEOUT", "90"))  # génération de la réponse
FALLBACK_TIMEOUT = float(os.getenv("FALLBACK_TIMEOUT", "90"))  # réponse de secours

log = setup("NOEUD 1", hide=("/callback/", "/result/"))
app = FastAPI()
app.include_router(router)

JOBS = {}
QUEUE = queue.Queue()  # FIFO garanti
_active = 0
_lock = threading.Lock()


class Job:
    def __init__(self, text, audio, ext, conv):
        self.rid = uuid.uuid4().hex
        self.text, self.audio, self.ext, self.conv = text, audio, ext, conv
        self.cv = threading.Condition()
        self.status = "queued"
        self.stage = "queued"
        self.transcript = text or None
        self.analysis = None
        self.response = None
        self.route = None
        self.no_info = False
        self.degraded = False
        self.error = None
        self.done = False
        self.t_submit = time.time()
        self.t_start = None

    def update(self, **kw):
        with self.cv:
            for k, v in kw.items():
                setattr(self, k, v)
            self.cv.notify_all()

    def wait_for(self, predicate, timeout):
        with self.cv:
            return self.cv.wait_for(predicate, timeout)


def _post(url, payload=None, data=None, files=None, timeout=10):
    try:
        if payload is not None:
            r = requests.post(url, json=payload, timeout=timeout)
        else:
            r = requests.post(url, data=data, files=files, timeout=timeout)
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        log(f"envoi impossible vers {url} ({type(e).__name__})")
        return False


def _send_job(base, path, job):
    """Envoie l'audio (ou le texte) à un nœud : /process (nœud 2) ou /fallback_process (nœud 3)."""
    if not base:
        return False
    data = {"request_id": job.rid, "reply_to": PUBLIC_URL,
            "conversation": json.dumps(job.conv), "text": job.text or ""}
    files = {"file": ("audio" + job.ext, job.audio)} if job.audio else None
    return _post(f"{base}{path}", data=data, files=files, timeout=15)


# --------------------------------------------------------------------------
# Orchestration d'une requête
# --------------------------------------------------------------------------
def _flow(job):
    job.update(status="transcribing" if job.audio else "analyzing", t_start=time.time())
    tag = job.rid[:8]
    log(f"requête {tag} prise en charge (attente en file : {job.t_start - job.t_submit:.1f} s)")

    # 1) Nœud 2 : transcription + analyse, puis il envoie directement au nœud 3
    sent = _send_job(CORE_URL, "/process", job)
    if sent:
        log(f"requête {tag} envoyée au nœud 2")
    ok = sent and job.wait_for(
        lambda: job.done or job.stage in ("forwarded", "llm_unreachable", "node2_error"),
        NODE2_TIMEOUT)
    if job.done:
        return
    if not ok or job.stage == "node2_error":
        why = ("injoignable" if not sent else
               "en erreur" if job.stage == "node2_error" else f"sans réponse après {NODE2_TIMEOUT:.0f} s")
        return _failover_stt(job, why)

    # 2) Nœud 3 : génération, réponse directe vers ce nœud
    if job.stage == "forwarded":
        job.wait_for(lambda: job.done or job.stage == "llm_unreachable", NODE3_TIMEOUT)
        if job.done:
            return
    why = ("injoignable" if job.stage == "llm_unreachable"
           else f"sans réponse après {NODE3_TIMEOUT:.0f} s")
    _failover_llm(job, why)


def _failover_stt(job, why):
    """Nœud 2 défaillant : le nœud 3 transcrit (petit Whisper) et répond."""
    log(f"requête {job.rid[:8]} : nœud 2 {why} -> bascule vers le nœud 3 (Whisper de secours)")
    record("failover", 0, stage="stt")
    job.update(status="failover_stt")
    if _send_job(LLM_URL, "/fallback_process", job):
        job.wait_for(lambda: job.done, FALLBACK_TIMEOUT)
    if not job.done:
        job.update(status="error", error="Les nœuds 2 et 3 ne répondent pas.", done=True)


def _failover_llm(job, why):
    """Nœud 3 défaillant : le nœud 2 génère la réponse avec son petit modèle."""
    log(f"requête {job.rid[:8]} : nœud 3 {why} -> bascule vers le nœud 2 (modèle de secours)")
    record("failover", 0, stage="llm")
    job.update(status="failover_llm")
    payload = {"request_id": job.rid, "reply_to": PUBLIC_URL,
               "text": job.transcript or "", "conversation": job.conv}
    if CORE_URL and _post(f"{CORE_URL}/fallback_generate", payload=payload):
        job.wait_for(lambda: job.done, FALLBACK_TIMEOUT)
    if not job.done:
        job.update(status="error", error="Les nœuds 2 et 3 ne répondent pas.", done=True)


def _wrap_up(job):
    if not job.done:
        job.update(status="error", error="Aucune réponse reçue.", done=True)
    total = (time.time() - job.t_submit) * 1000
    queue_ms = ((job.t_start or time.time()) - job.t_submit) * 1000
    record("request", total, route=job.route or "error", queue_ms=round(queue_ms),
           ok=job.status == "done")
    log(f"requête {job.rid[:8]} terminée en {total:.0f} ms ({job.route or 'erreur'})")
    if job.no_info and CORE_URL and job.transcript:  # hors du chemin de réponse
        _post(f"{CORE_URL}/log_unanswered",
              payload={"text": job.transcript, "conversation": job.conv})


def _worker():
    global _active
    while True:
        job = QUEUE.get()  # FIFO : premier arrivé, premier servi
        with _lock:
            _active += 1
        try:
            _flow(job)
        except Exception as e:
            log(f"requête {job.rid[:8]} : erreur interne ({type(e).__name__})")
        finally:
            _wrap_up(job)
            with _lock:
                _active -= 1
            QUEUE.task_done()


@app.on_event("startup")
def _start():
    if not PUBLIC_URL:
        log("ATTENTION : GATEWAY_PUBLIC_URL non défini, les nœuds 2 et 3 ne pourront pas répondre")
    for _ in range(MAX_CONCURRENT):
        threading.Thread(target=_worker, daemon=True).start()
    log(f"prêt : {MAX_CONCURRENT} requête(s) simultanée(s), file de {MAX_QUEUE} places")


# --------------------------------------------------------------------------
# API pour l'interface (Streamlit)
# --------------------------------------------------------------------------
def _position(job):
    with QUEUE.mutex:
        ids = [j.rid for j in QUEUE.queue]
    return ids.index(job.rid) + 1 if job.rid in ids else 0


@app.post("/submit")
async def submit(text: str = Form(""), conversation: str = Form("[]"),
                 file: UploadFile | None = File(None)):
    audio, ext = None, ".wav"
    if file is not None:
        audio = await file.read()
        name = file.filename or "audio.wav"
        ext = ("." + name.rsplit(".", 1)[-1]) if "." in name else ".wav"
    if not audio and not text.strip():
        return JSONResponse({"error": "message vide"}, status_code=400)
    if QUEUE.qsize() >= MAX_QUEUE:
        return JSONResponse({"error": "file d'attente pleine"}, status_code=429)
    for k in [k for k, j in JOBS.items() if j.done and time.time() - j.t_submit > 600]:
        del JOBS[k]
    job = Job(text.strip(), audio, ext, json.loads(conversation))
    JOBS[job.rid] = job
    QUEUE.put(job)
    return {"request_id": job.rid, "position": _position(job)}


@app.get("/result/{rid}")
def result(rid: str):
    job = JOBS.get(rid)
    if job is None:
        return JSONResponse({"error": "inconnu"}, status_code=404)
    return {"status": job.status, "position": _position(job) if job.status == "queued" else 0,
            "transcript": job.transcript, "analysis": job.analysis,
            "response": job.response, "route": job.route, "no_info": job.no_info,
            "degraded": job.degraded, "error": job.error}


@app.get("/queue")
def queue_state():
    return {"queued": QUEUE.qsize(), "active": _active,
            "max_concurrent": MAX_CONCURRENT, "max_queue": MAX_QUEUE}


# --------------------------------------------------------------------------
# Callbacks : appelés par les nœuds 2 et 3
# --------------------------------------------------------------------------
class StatusIn(BaseModel):
    request_id: str
    stage: str
    text: str | None = None
    analysis: dict | None = None


class ResultIn(BaseModel):
    request_id: str
    response: str
    analysis: dict | None = None
    route: str = "nominal"
    no_info: bool = False
    degraded: bool = False


@app.post("/callback/status")
def cb_status(s: StatusIn):
    job = JOBS.get(s.request_id)
    if job is None or job.done:
        return {"ok": False}
    kw = {"stage": s.stage}
    if s.text is not None:
        kw["transcript"] = s.text
    if s.analysis is not None:
        kw["analysis"] = s.analysis
    if s.stage == "forwarded":
        kw["status"] = "generating"
    job.update(**kw)
    return {"ok": True}


@app.post("/callback/result")
def cb_result(r: ResultIn):
    job = JOBS.get(r.request_id)
    if job is None or job.done:  # résultat tardif ignoré : le premier arrivé gagne
        return {"ok": False}
    kw = {"response": r.response, "route": r.route, "no_info": r.no_info,
          "degraded": r.degraded, "status": "done", "done": True}
    if r.analysis is not None:
        kw["analysis"] = r.analysis
    job.update(**kw)
    return {"ok": True}
