"""Journal propre à chaque nœud : n'affiche que les tâches exécutées par ce nœud.

setup("NOEUD 2") retourne une fonction log(msg) et retire du journal d'accès uvicorn
le bruit des requêtes du dashboard (/metrics, /events, /queue, /health...).
"""
import logging
import time

_BASE = ("/metrics", "/events", "/queue", "/health", "/favicon", "/docs", "/openapi")


def setup(label, hide=()):
    patterns = _BASE + tuple(hide)

    class _Quiet(logging.Filter):
        def filter(self, record):
            msg = record.getMessage()
            return not any(p in msg for p in patterns)

    logging.getLogger("uvicorn.access").addFilter(_Quiet())

    def log(msg):
        print(f"{time.strftime('%H:%M:%S')} [{label}] {msg}", flush=True)

    return log
