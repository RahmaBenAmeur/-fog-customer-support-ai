"""Dashboard fog computing : répartition des ressources entre les 3 nœuds fog.

Lancer sur le nœud 1 :
    set CORE_URL=http://IP_N2:8001
    set LLM_URL=http://IP_N3:8002
    streamlit run dashboard.py --server.port 8502

Le dashboard n'affiche que des mesures (CPU, RAM, durées) : jamais le contenu
des messages des clients.
"""
import os
import time

import pandas as pd
import requests
import streamlit as st

N1 = "Nœud 1 : passerelle"
N2 = "Nœud 2 : parole et analyse"
N3 = "Nœud 3 : LLM"

NODES = {
    N1: os.getenv("GATEWAY_AGENT", "http://localhost:8003"),
    N2: os.getenv("CORE_URL", "http://IP_N2:8001"),
    N3: os.getenv("LLM_URL", "http://IP_N3:8002"),
}
REFRESH_S = 2
HISTORY = 150  # points gardés par nœud

st.set_page_config(page_title="Fog dashboard", layout="wide")
st.title("Fog computing : répartition des ressources")
st.caption("Grappe locale de 3 nœuds fog : aucun service cloud, les données restent sur le réseau local.")

if "hist" not in st.session_state:
    st.session_state.hist = []


def get(url, path):
    try:
        r = requests.get(url + path, timeout=2)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def avg(events, kind):
    vals = [e["ms"] for e in events if e["kind"] == kind]
    return round(sum(vals) / len(vals)) if vals else 0


@st.fragment(run_every=REFRESH_S)
def live():
    now = time.strftime("%H:%M:%S")
    metrics = {name: get(url, "/metrics") for name, url in NODES.items()}

    # --- 1. Une colonne par nœud -------------------------------------------
    used_cores = {}
    for col, (name, m) in zip(st.columns(3), metrics.items()):
        with col:
            st.subheader(name)
            if m is None:
                st.error("Hors ligne")
                continue
            st.caption(f'{m["host"]} · {m["cpu_count"]} threads')
            a, b = st.columns(2)
            a.metric("CPU", f'{m["cpu_percent"]:.0f} %')
            b.metric("RAM", f'{m["ram_used_gb"]:.1f} / {m["ram_total_gb"]:.0f} Go')
            st.progress(min(int(m["cpu_percent"]), 100) / 100, text="CPU")
            st.progress(min(int(m["ram_percent"]), 100) / 100, text="RAM")
            used_cores[name] = m["cpu_percent"] / 100 * m["cpu_count"]
            st.session_state.hist.append(
                {"t": now, "noeud": name, "cpu": m["cpu_percent"], "ram": m["ram_percent"]}
            )
            if m["processes"]:
                df_p = pd.DataFrame(m["processes"])[["name", "cpu", "ram_mb"]]
                df_p.columns = ["processus", "CPU (% d'un coeur)", "RAM (Mo)"]
                st.dataframe(df_p, hide_index=True, width="stretch")

    # --- 2. Historique + répartition ---------------------------------------
    st.session_state.hist = st.session_state.hist[-HISTORY * 3:]
    df = pd.DataFrame(st.session_state.hist)
    c1, c2, c3 = st.columns(3)
    if not df.empty:
        c1.markdown("**CPU (%) dans le temps**")
        c1.line_chart(df.pivot_table(index="t", columns="noeud", values="cpu"))
        c2.markdown("**RAM (%) dans le temps**")
        c2.line_chart(df.pivot_table(index="t", columns="noeud", values="ram"))
    if used_cores:
        total = sum(used_cores.values()) or 1
        c3.markdown("**Part de la charge CPU totale (%)**")
        c3.bar_chart(pd.Series({k: v / total * 100 for k, v in used_cores.items()}))

    # --- 3. Routage, tolérance aux pannes, activité -------------------------
    st.divider()
    st.subheader("Routage et tolérance aux pannes")
    gw_ev = get(NODES[N1], "/events") or []
    core_ev = get(NODES[N2], "/events") or []
    llm_ev = get(NODES[N3], "/events") or []
    q = get(NODES[N1], "/queue") or {}

    reqs = [e for e in gw_ev if e["kind"] == "request"]
    routes = {}
    for e in reqs:
        routes[e.get("route", "?")] = routes.get(e.get("route", "?"), 0) + 1
    n_fail = sum(e["kind"] == "failover" for e in gw_ev)
    local_only = routes.get("node2_local", 0) / len(reqs) * 100 if reqs else 0
    wait_ms = round(sum(e.get("queue_ms", 0) for e in reqs) / len(reqs)) if reqs else 0

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("File d'attente", q.get("queued", "-"))
    k2.metric("En cours", f'{q.get("active", "-")} / {q.get("max_concurrent", "-")}')
    k3.metric("Requêtes terminées", len(reqs))
    k4.metric("Bascules (failover)", n_fail)
    k5.metric("Traitées par le nœud 2 seul", f"{local_only:.0f} %")

    r1, r2 = st.columns(2)
    r1.markdown("**Routes empruntées**")
    if routes:
        r1.bar_chart(pd.Series(routes))
    r2.markdown("**Latence moyenne par étape (ms)**")
    r2.bar_chart(
        pd.Series(
            {
                "attente en file (nœud 1)": wait_ms,
                "requête complète (nœud 1)": avg(gw_ev, "request"),
                "transcription (nœud 2)": avg(core_ev, "transcribe"),
                "analyse (nœud 2)": avg(core_ev, "analyze"),
                "génération (nœud 3)": avg(llm_ev, "generate"),
            }
        )
    )

    st.markdown("**Derniers événements (tous nœuds)**")
    rows = sorted(
        [{**e, "nœud": "1"} for e in gw_ev]
        + [{**e, "nœud": "2"} for e in core_ev]
        + [{**e, "nœud": "3"} for e in llm_ev],
        key=lambda e: e["t"],
        reverse=True,
    )[:12]
    if rows:
        df_e = pd.DataFrame(rows)
        df_e["heure"] = df_e["t"].apply(lambda t: time.strftime("%H:%M:%S", time.localtime(t)))
        for col in ("route", "stage"):
            if col not in df_e:
                df_e[col] = ""
        df_e["détail"] = df_e["route"].fillna("") + df_e["stage"].fillna("")
        st.dataframe(df_e[["heure", "nœud", "kind", "ms", "détail"]], hide_index=True,
                     width="stretch")


live()
