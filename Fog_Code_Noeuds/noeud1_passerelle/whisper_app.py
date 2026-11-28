"""Nœud 1 : interface voix + texte. Elle parle uniquement à la passerelle (gateway_node).

Lancer : streamlit run whisper_app.py        (GATEWAY_URL par défaut : http://localhost:8003)
"""
import hashlib
import json
import os
import time

import requests
import streamlit as st

GATEWAY = os.getenv("GATEWAY_URL", "http://localhost:8003").rstrip("/")
POLL_S = 0.5
MAX_WAIT_S = 420

STATUS = {
    "queued": "En file d'attente",
    "transcribing": "Transcription en cours (nœud 2)",
    "analyzing": "Analyse en cours (nœud 2)",
    "generating": "Génération de la réponse (nœud 3)",
    "failover_stt": "Bascule : le nœud 3 transcrit et répond (mode dégradé)",
    "failover_llm": "Bascule : le nœud 2 génère la réponse (modèle de secours)",
}
ROUTES = {
    "nominal": "Chemin nominal : nœud 2, puis nœud 3",
    "node2_local": "Réponse locale du nœud 2 (sans le nœud 3)",
    "failover_llm": "Bascule : réponse générée par le nœud 2 (modèle de secours)",
    "failover_stt": "Bascule : transcription et réponse par le nœud 3 (mode dégradé)",
}

st.set_page_config(page_title="Assistant support client", layout="wide")
st.title("Assistant de support client")

ss = st.session_state
ss.setdefault("messages", [])  # affichage : role, content, analysis, route
ss.setdefault("conversation", [])  # historique envoyé aux nœuds : role, content
ss.setdefault("audio_n", 0)  # change à chaque nouvelle conversation (réinitialise le widget)
ss.setdefault("done_audio", [])


def render(m):
    with st.chat_message(m["role"]):
        st.write(m["content"])
        if m["role"] != "assistant":
            return
        if m.get("degraded"):
            st.warning("Mode dégradé : les données de commande sont indisponibles.")
        if m.get("route"):
            st.caption(ROUTES.get(m["route"], m["route"]))
        a = m.get("analysis") or {}
        if a:
            with st.expander("Analyse"):
                c1, c2, c3 = st.columns(3)
                c1.metric("Intention", a.get("intent", "-"))
                c2.metric("Sentiment", a.get("sentiment", "-"))
                c3.metric("Priorité", a.get("priority", "-"))
                if a.get("state"):
                    st.caption(f"État : {a['state']}")
                if a.get("order"):
                    st.json(a["order"])
                if a.get("refund"):
                    st.json(a["refund"])


def submit(text="", audio=None):
    files = {"file": ("audio.wav", audio)} if audio else None
    r = requests.post(f"{GATEWAY}/submit",
                      data={"text": text, "conversation": json.dumps(ss.conversation)},
                      files=files, timeout=30)
    if r.status_code == 429:
        return None
    r.raise_for_status()
    return r.json()["request_id"]


def wait(rid):
    holder, t0 = st.empty(), time.time()
    while time.time() - t0 < MAX_WAIT_S:
        j = requests.get(f"{GATEWAY}/result/{rid}", timeout=10).json()
        label = STATUS.get(j["status"], j["status"])
        if j["status"] == "queued":
            label += f" (position {j.get('position', '?')})"
        if j.get("transcript"):
            label += f"\n\nTranscription : {j['transcript']}"
        if j["status"] in ("done", "error"):
            holder.empty()
            return j
        holder.info(label)
        time.sleep(POLL_S)
    holder.empty()
    return {"status": "error", "error": "Délai dépassé."}


def handle(text="", audio=None):
    if text:
        render({"role": "user", "content": text})
    rid = submit(text, audio)
    if rid is None:
        st.warning("Le service est saturé, réessayez dans un instant.")
        return
    j = wait(rid)
    if j["status"] != "done":
        st.error(j.get("error") or "Erreur.")
        return
    user_text = j.get("transcript") or text
    reply = {"role": "assistant", "content": j["response"], "analysis": j.get("analysis"),
             "route": j.get("route"), "degraded": j.get("degraded")}
    if not text:  # voix : on affiche la transcription avec la réponse
        render({"role": "user", "content": user_text})
    render(reply)
    ss.messages += [{"role": "user", "content": user_text}, reply]
    ss.conversation += [{"role": "user", "content": user_text},
                        {"role": "assistant", "content": j["response"]}]


with st.sidebar:
    st.header("Conversation")
    if st.button("Nouvelle conversation"):
        ss.messages, ss.conversation, ss.done_audio = [], [], []
        ss.audio_n += 1  # nouveau widget audio : l'ancien enregistrement n'est pas rejoué
        st.rerun()
    try:
        q = requests.get(f"{GATEWAY}/queue", timeout=2).json()
        st.metric("File d'attente", q["queued"])
        st.metric("En cours de traitement", q["active"])
    except requests.RequestException:
        st.error("Passerelle injoignable")

for m in ss.messages:
    render(m)

audio = st.audio_input("Parler", key=f"audio_{ss.audio_n}")
prompt = st.chat_input("Écrivez votre message")

if prompt:
    handle(text=prompt)
elif audio is not None:
    data = audio.getvalue()
    digest = hashlib.md5(data).hexdigest()
    if digest not in ss.done_audio:  # un enregistrement n'est traité qu'une fois
        ss.done_audio.append(digest)
        handle(audio=data)
