"""Phase 2c : copie quotidienne de la base et relances des candidatures sans réponse."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from jobagent import notify, sauvegarde
from jobagent.models import Offer
from jobagent.store import Store

NOW = datetime(2026, 12, 20, 9, 15, tzinfo=timezone.utc)


def offre(store, nom, statut, il_y_a_jours):
    i = store.add(Offer(source="adzuna", source_id=nom, url=f"https://ex.test/{nom}", title=nom, company="Acme"), "2026-12-01T08:00:00Z")
    quand = (NOW - timedelta(days=il_y_a_jours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.set_statut(i, statut, quand=quand)
    return i


def test_relances_selectionne_postulees_assez_anciennes():
    s = Store(":memory:")
    offre(s, "ancienne", "postulée", 17)
    offre(s, "limite", "postulée", 10)
    offre(s, "recente", "postulée", 9)
    offre(s, "repondue", "réponse", 30)
    offre(s, "ecartee", "écartée", 40)
    r = s.relances(10, NOW)
    assert [(o["title"], o["jours"]) for o in r] == [("ancienne", 17), ("limite", 10)]


def test_lignes_relances_le_jour_du_delai_puis_chaque_semaine():
    s = Store(":memory:")
    for nom, j in (("a", 10), ("b", 11), ("c", 17), ("d", 24)):
        offre(s, nom, "postulée", j)
    lignes = notify.lignes_relances(s.relances(10, NOW), 10)
    texte = "\n".join(lignes)
    assert "a — Acme (10 j)" in texte and "c — Acme (17 j)" in texte and "d — Acme (24 j)" in texte and "b —" not in texte
    assert notify.lignes_relances([], 10) == []


def test_resume_contient_les_relances_meme_sans_nouvelle_offre():
    texte = notify.format_summary("20/12/2026", [], 5, 50, {}, [], relances=["📌 À relancer (1) : x"])
    assert "À relancer" in texte


def test_sauvegarde_copie_coherente_et_rotation(tmp_path):
    db = tmp_path / "data" / "jobs.db"
    s = Store(db)
    offre(s, "x", "postulée", 3)
    s.close()
    for jour in range(1, 6):
        sauvegarde.sauvegarder(db, garder=3, now=datetime(2026, 12, jour, 9, 15, tzinfo=timezone.utc))
    noms = sorted(p.name for p in (tmp_path / "data" / "sauvegardes").iterdir())
    assert noms == ["jobs-20261203.db", "jobs-20261204.db", "jobs-20261205.db"]
    copie = sqlite3.connect(str(tmp_path / "data" / "sauvegardes" / noms[-1]))
    assert copie.execute("SELECT count(*) FROM offers").fetchone()[0] == 1
    copie.close()
    import os, stat
    assert stat.S_IMODE(os.stat(tmp_path / "data" / "sauvegardes" / noms[-1]).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "data" / "sauvegardes").st_mode) == 0o700


def test_sauvegarde_sans_base(tmp_path):
    assert sauvegarde.sauvegarder(tmp_path / "absente.db") is None
