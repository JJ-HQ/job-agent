"""Copie quotidienne de la base (offres, journal des candidatures, brouillons) dans data/sauvegardes/.

Utilise l'API de sauvegarde de SQLite : la copie est cohérente même si la page web écrit pendant ce temps.
Les copies contiennent des données personnelles : dossier 700, fichiers 600, jamais dans Git (data/ est ignoré).
"""
import os
import re
import sqlite3
from pathlib import Path

NOM = re.compile(r"^jobs-(\d{8})\.db$")


def sauvegarder(db_path, garder=14, now=None):
    """Copie jobs.db vers jobs-AAAAMMJJ.db (écrase celle du jour), puis ne garde que les `garder` plus récentes.
    Retourne le chemin de la copie, ou None si la base n'existe pas."""
    from .util import utcnow
    source = Path(db_path)
    if not source.exists():
        return None
    dossier = source.parent / "sauvegardes"
    dossier.mkdir(mode=0o700, exist_ok=True)
    os.chmod(dossier, 0o700)
    cible = dossier / f"jobs-{(now or utcnow()).strftime('%Y%m%d')}.db"
    temporaire = cible.with_suffix(".tmp")
    temporaire.unlink(missing_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(temporaire))
    try:
        src.backup(dst)
        verdict = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if verdict != "ok":
        temporaire.unlink(missing_ok=True)
        raise RuntimeError("copie de la base refusée : contrôle d'intégrité en échec")
    os.chmod(temporaire, 0o600)
    os.replace(temporaire, cible)
    anciennes = sorted((p for p in dossier.iterdir() if NOM.match(p.name)), key=lambda p: p.name, reverse=True)
    for p in anciennes[max(garder, 1):]:
        p.unlink()
    return cible
