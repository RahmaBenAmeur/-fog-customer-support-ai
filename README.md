# Assistant de support client vocal : architecture Fog Computing sur 3 nœuds

Assistant de service client **vocal et texte** pour une boutique en ligne. Le client parle (ou écrit) : le message est transcrit, analysé (intention, sentiment, priorité), puis une réponse est générée par un LLM **local** à partir d'une base SQLite de commandes.

Le projet déploie cette chaîne sur **trois PC formant une grappe fog**, sur un réseau local. Objectifs :

- **tout reste en local** : aucun cloud ni API externe, les modèles tournent hors ligne ;
- **les données des clients sont réservées** : elles ne quittent jamais la grappe ;
- **répartition de la charge** entre trois nœuds spécialisés, avec un dashboard de ressources ;
- **tolérance aux pannes** : bascule automatique si un nœud ne répond pas ;
- **gestion de la concurrence** : file d'attente FIFO pour plusieurs utilisateurs simultanés.

---

## 1. Architecture

```mermaid
sequenceDiagram
    participant U as Client (navigateur et micro)
    participant N1 as Noeud 1 - passerelle
    participant N2 as Noeud 2 - parole et analyse
    participant N3 as Noeud 3 - LLM
    U->>N1: message (voix ou texte)
    N1->>N1: file d'attente FIFO
    N1->>N2: audio ou texte (/process)
    N2->>N2: Whisper, intention, sentiment, base de donnees
    N2-->>N1: statuts (transcription, analyse)
    N2->>N3: prompt prepare (/generate)
    N3->>N3: generation Ollama
    N3->>N1: reponse (callback direct)
    N1->>U: affichage de la reponse
    N1->>N1: mise a jour du dashboard
```

La réponse du nœud 3 revient **directement au nœud 1**, sans repasser par le nœud 2. Quand la réponse ne demande pas le LLM (par exemple « donnez-moi l'email de la commande »), le nœud 2 répond lui-même au nœud 1.

### Rôle de chaque nœud

| Nœud | Rôle | Technologies | Port |
|---|---|---|---|
| **Nœud 1 : passerelle** | Interface (texte et micro), orchestration des requêtes, file FIFO, timeouts et bascule, dashboard | Streamlit, FastAPI, psutil | 8003 (passerelle), 8501 (application), 8502 (dashboard) |
| **Nœud 2 : parole et analyse** | Transcription (Whisper), classification d'intention, sentiment, priorité, base de commandes, vérification de l'email, préparation du prompt | faster-whisper, scikit-learn, DistilBERT (transformers), SQLite, FastAPI | 8001 |
| **Nœud 3 : LLM** | Génération de la réponse | Ollama, FastAPI | 8002 |

Chaque nœud expose aussi `/metrics` (CPU, RAM, processus) et `/events` (durées par étape, jamais le contenu des messages), lus par le dashboard.

### Points d'accès (HTTP)

| Nœud | Route | Usage |
|---|---|---|
| 1 | `POST /submit`, `GET /result/{id}`, `GET /queue` | Interface : envoi d'un message, suivi, état de la file |
| 1 | `POST /callback/status`, `POST /callback/result` | Reçoit les statuts et la réponse des nœuds 2 et 3 |
| 2 | `POST /process` | Reçoit l'audio ou le texte (flux nominal) |
| 2 | `POST /fallback_generate` | Secours : génération avec un petit modèle Ollama |
| 2 | `POST /log_unanswered` | Enregistre une question sans réponse en base |
| 3 | `POST /generate` | Reçoit le prompt du nœud 2 (flux nominal) |
| 3 | `POST /fallback_process` | Secours : transcription et réponse si le nœud 2 est en panne |
| 3 | `POST /llm` | Appel direct au modèle (test) |
| tous | `GET /health`, `GET /metrics`, `GET /events` | Santé et mesures |

---

## 2. Mécanismes

### 2.1 Routage direct entre nœuds

Le nœud 1 envoie l'audio au nœud 2. Après la transcription et l'analyse, le nœud 2 envoie le **prompt préparé** (transcription, historique et données de commande vérifiées) au nœud 3. Le prompt est préparé sur le nœud 2 parce que la base des commandes et la vérification de l'email s'y trouvent. Le nœud 3 envoie la réponse au nœud 1, qui l'affiche et met à jour le dashboard.

### 2.2 File d'attente FIFO

Toutes les requêtes (texte ou voix, de tous les utilisateurs) passent par la passerelle :

- elles entrent dans une file `queue.Queue` : **premier arrivé, premier servi** ;
- `MAX_CONCURRENT` requêtes sont traitées en même temps (2 par défaut), les autres attendent ;
- `MAX_QUEUE` places d'attente (10 par défaut) : au-delà, la passerelle refuse avec le code `429`, et l'interface affiche « service saturé » ;
- l'interface affiche la position dans la file, le dashboard montre la file et les requêtes en cours.

### 2.3 Tolérance aux pannes : timeouts et bascule (failover)

Le nœud 1 chronomètre chaque étape.

```mermaid
flowchart TD
    A["Requête sortie de la file FIFO"] --> B["Envoi au nœud 2"]
    B -->|"réponse avant NODE2_TIMEOUT"| C["Le nœud 2 envoie le prompt au nœud 3"]
    B -->|"silence, erreur ou nœud arrêté"| F1["Bascule : le nœud 3 transcrit avec un petit Whisper et répond (mode dégradé)"]
    C -->|"réponse avant NODE3_TIMEOUT"| D["Réponse affichée"]
    C -->|"silence ou nœud arrêté"| F2["Bascule : le nœud 2 génère avec un petit modèle Ollama"]
    F1 --> D
    F2 --> D
```

| Panne | Détection | Reprise |
|---|---|---|
| **Nœud 3 injoignable ou trop lent** | Échec d'envoi immédiat, ou délai `NODE3_TIMEOUT` dépassé | Le nœud 1 demande au nœud 2 de générer la réponse avec un petit modèle Ollama de secours, puis de la renvoyer au nœud 1 |
| **Nœud 2 injoignable ou trop lent** | Échec d'envoi immédiat, erreur, ou délai `NODE2_TIMEOUT` dépassé | Le nœud 1 demande au nœud 3 de transcrire (petit Whisper de secours) et de générer la réponse |

Détails :

- Un résultat qui arrive après une bascule est **ignoré** : le premier arrivé gagne.
- En mode dégradé (nœud 2 en panne), le nœud 3 n'a pas la base des commandes : il répond aux questions générales et invite le client à réessayer pour les questions de commande. L'interface affiche un avertissement.
- Si les deux nœuds échouent, l'utilisateur reçoit un message d'erreur.

### 2.4 Journaux isolés par nœud

Chaque nœud n'affiche dans son terminal que **les tâches qu'il exécute lui-même**, préfixées par `[NOEUD 1]`, `[NOEUD 2]` ou `[NOEUD 3]`. Le bruit du dashboard (`/metrics`, `/events`, `/queue`) est retiré du journal d'accès (`nodelog.py`). 

### 2.5 Dashboard

Une application Streamlit sur le nœud 1 interroge les 3 nœuds régulièrement et affiche :

- le CPU et la RAM de chaque nœud, et la part de la charge totale ;
- les processus principaux (Ollama, Python...) ;
- la file d'attente, les requêtes en cours, les routes empruntées et le nombre de bascules ;
- la latence moyenne par étape (attente, transcription, analyse, génération).



---



## 4. Fichiers nécessaires pour chaque nœud (Les fichiers existent dans le dossier Fog_Code_Noeuds)

| Nœud | Fichiers de code | Données | Bibliothèques |
|---|---|---|---|
| **1** | `gateway_node.py`, `whisper_app.py`, `dashboard.py`, `metrics.py`, `nodelog.py` | | 
| **2** | `core_node.py`, `metrics.py`, `nodelog.py`, `whisper_service.py`, `transcript_cleanup.py`, `chatbot/` (`support_context.py`, `whisper_pipeline.py` et leurs dépendances) | `customer_support.db`, `Intent_Classification/intent_classifier.pkl`, `Sentiment_Classification/amazon_distilbert/` (dont `model.safetensors`) | 
| **3** | `llm_node.py`, `metrics.py`, `nodelog.py` | | 

> **`model.safetensors` n'est pas dans le dépôt** (fichier trop gros pour GitHub). Il doit être copié à la main dans `Sentiment_Classification/amazon_distilbert/` sur le nœud 2. Sans lui, le nœud 2 plante au démarrage.



## 5. Installation

### Pour les 3 PC

1. Même réseau local **Privé**.
2. Python **3.11 ou 3.12** (pas 3.14), Git.
3. Relever l'adresse IPv4 de chaque PC avec `ipconfig`. Dans ce README : `IP_N1`, `IP_N2`, `IP_N3`.
4. Cloner le dépôt, créer l'environnement et installer les paquets du nœud (remplacer `N` par 1, 2 ou 3) :

```powershell
git clone URL_DU_DEPOT
cd NOM_DU_DOSSIER
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements-nodeN.txt
```

#### Remarque : les fichiers du dossier noeud2_parole_analyse existent déjà dans cette version ; il faut les modifier s'il ne s'agit pas du nœud 2.

Les commandes sont en PowerShell. En cmd, `$env:NOM="valeur"` devient `set NOM=valeur`.

### Nœud 3 (LLM)

```powershell
ollama pull llama3.2:3b
python -c "from faster_whisper import WhisperModel; WhisperModel('tiny', device='cpu', compute_type='int8')"
netsh advfirewall firewall add rule name=llm8002 dir=in action=allow protocol=TCP localport=8002 profile=private remoteip=localsubnet
```

La deuxième commande télécharge le petit Whisper de secours (internet nécessaire une fois). Le pare-feu se configure dans un terminal administrateur.

### Nœud 2 (parole et analyse)

1. Copier `model.safetensors` dans `Sentiment_Classification/amazon_distilbert/`.
2. Copier les fichiers de dossier `noeud2_parole_analyse` à la racine du dépôt,
2. Installer un modèle Ollama de secours : `ollama pull llama3.2:1b` (ou réutiliser un modèle déjà installé avec `FALLBACK_MODEL`, voir plus bas).
3. Au premier lancement, le modèle Whisper « small » est téléchargé (internet nécessaire).
4. Pare-feu (terminal administrateur) :

```powershell
netsh advfirewall firewall add rule name=core8001 dir=in action=allow protocol=TCP localport=8001 profile=private remoteip=localsubnet
```

Si la base `customer_support.db` du dépôt n'est pas celle de démonstration, `python update_database.py` la recrée (avec une sauvegarde).

### Nœud 1 (passerelle)

Pare-feu (terminal administrateur) : le port 8003 reçoit les réponses des nœuds 2 et 3.

```powershell
netsh advfirewall firewall add rule name=gateway8003 dir=in action=allow protocol=TCP localport=8003 profile=private remoteip=localsubnet
```

---

## 6. Lancement

**Ordre : nœud 3, puis nœud 2, puis nœud 1.** Toutes les commandes se lancent **depuis la racine du dépôt**, venv activé. Une variable d'environnement ne vit que dans son terminal : définissez-la dans le terminal où vous lancez `uvicorn` ou `streamlit`.

**Nœud 3**
```powershell
$env:LLM_MODEL="llama3.2:3b"
python -m uvicorn llm_node:app --host 0.0.0.0 --port 8002
```
Chauffez le modèle (le premier appel est lent) via `http://IP_N3:8002/docs`, `POST /llm` avec `{"messages":[{"role":"user","content":"Say hello."}]}`.

**Nœud 2**
```powershell
$env:LLM_URL="http://IP_N3:8002"
$env:FALLBACK_MODEL="llama3.2:1b"
python -m uvicorn core_node:app --host 0.0.0.0 --port 8001
```

**Nœud 1** (trois terminaux)
```powershell
# A : passerelle
$env:CORE_URL="http://IP_N2:8001"
$env:LLM_URL="http://IP_N3:8002"
$env:GATEWAY_PUBLIC_URL="http://IP_N1:8003"
python -m uvicorn gateway_node:app --host 0.0.0.0 --port 8003

# B : application
streamlit run whisper_app.py

# C : dashboard
$env:CORE_URL="http://IP_N2:8001"
$env:LLM_URL="http://IP_N3:8002"
streamlit run dashboard.py --server.port 8502
```

L'application s'ouvre sur `http://localhost:8501` et le dashboard sur `http://localhost:8502`. Le micro ne fonctionne que sur `localhost` (ou en HTTPS) : ouvrez l'application sur le nœud 1.

Vérifier chaque nœud avant de passer au suivant : `http://IP_Nx:PORT/health` (ou `/queue` pour la passerelle).

### Variables de configuration

| Variable | Nœud | Défaut | Rôle |
|---|---|---|---|
| `CORE_URL` | 1 (passerelle, dashboard) | - | Adresse du nœud 2 |
| `LLM_URL` | 1, 2 | - | Adresse du nœud 3 |
| `GATEWAY_PUBLIC_URL` | 1 | - | Adresse de la passerelle **vue par les nœuds 2 et 3** (obligatoire) |
| `GATEWAY_URL` | 1 (application) | `http://localhost:8003` | Adresse de la passerelle pour l'interface |
| `MAX_CONCURRENT` | 1 | 2 | Requêtes traitées en même temps |
| `MAX_QUEUE` | 1 | 10 | Places dans la file d'attente |
| `NODE2_TIMEOUT` | 1 | 45 s | Délai accordé au nœud 2 (transcription et analyse) |
| `NODE3_TIMEOUT` | 1 | 90 s | Délai accordé au nœud 3 (génération) |
| `FALLBACK_TIMEOUT` | 1 | 90 s | Délai accordé à la réponse de secours |
| `FALLBACK_MODEL` | 2 | `llama3.2:1b` | Modèle Ollama de secours du nœud 2 |
| `LLM_MODEL` | 3 | `llama3.2:3b` | Modèle Ollama principal (doit exister dans `ollama list`) |
| `WHISPER_FALLBACK_MODEL` | 3 | `tiny` | Whisper de secours du nœud 3 |
| `GATEWAY_AGENT` | 1 (dashboard) | `http://localhost:8003` | Adresse de la passerelle pour le dashboard |



---

## 7. Scénarios de test

| # | Scénario | Résultat attendu |
|---|---|---|
| 1 | Question générale (`Hello, what are your opening hours?`) | Réponse via les nœuds 2 puis 3 |
| 2 | `Where is my order ORD001?`, puis `alice@example.com` | D'abord la demande d'email (réponse locale du nœud 2), puis les détails de la commande |
| 3 | Message vocal | Transcription affichée, puis la réponse |
| 4 | Arrêt du nœud 3, puis une question | Bascule : le nœud 2 répond avec son modèle de secours |
| 5 | Arrêt du nœud 2, puis une question | Bascule : le nœud 3 transcrit et répond en mode dégradé |
| 6 | Passerelle lancée avec `NODE3_TIMEOUT=3` | Bascule sur délai dépassé |
| 7 | `MAX_CONCURRENT=1`, `MAX_QUEUE=2`, 4 messages simultanés (4 onglets) | Positions dans la file, puis refus « service saturé » |


