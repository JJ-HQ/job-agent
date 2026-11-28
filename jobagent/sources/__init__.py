"""Registre des sources. Une source = un module avec NAME, ENV et search(...).

Pour en ajouter une : créer le module, l'ajouter ci-dessous et dans config.example.yml.
Une source qui a besoin de codes INSEE déclare USES_COMMUNES = True.
"""
from . import adzuna, france_travail, jooble

SOURCES = {m.NAME: m for m in (adzuna, jooble, france_travail)}


def call_search(module, query, place, recherche, env):
    """Appelle search() d'une source avec les réglages de recherche."""
    extra = {"communes": recherche.get("communes_insee", {})} if getattr(module, "USES_COMMUNES", False) else {}
    return module.search(query, place, recherche["rayon_km"], recherche["anciennete_max_jours"], env, **extra)
