import copy
from pathlib import Path

import yaml

from .errors import ConfigError

DEFAULTS = {
    "recherche": {
        "intitules": [],
        "lieux": [],
        "rayon_km": 30,
        "contrats": "tous",
        "teletravail": "tous",
        "anciennete_max_jours": 14,
        "mots_exclus": [],
        "titre_exclu": [],
        "titre_requis": [],
        "communes_insee": {},
    },
    "sources": {"adzuna": True, "jooble": False, "france_travail": False, "mail_alertes": False},
    "alertes_mail": {},
    "scoring": {
        "ollama_url": "http://localhost:11434",
        "modele": "",
        "offres_max_par_jour": 40,
        "profil_recherche": "",
    },
    "resume": {"meilleures_offres": 5, "score_minimum": 50},
    "preparation": {"automatique": True, "seuil": 70, "max_par_jour": 5},
    "relances": {"delai_jours": 10},
    "sauvegarde": {"garder": 14},
    "entreprises": {"metiers": {}, "distance_km": 30, "max_resultats": 25},
    "web": {"hote": "0.0.0.0", "port": 8090, "session_heures": 12},
}

CONTRATS = {"tous", "CDI", "CDD", "intérim", "freelance", "stage", "alternance"}
TELETRAVAIL = {"tous", "oui", "non"}


def _merge(base, extra):
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def load_env(path):
    """Lit un fichier .env (CLE=valeur). Ne modifie pas l'environnement et n'affiche rien."""
    env = {}
    p = Path(path)
    if not p.exists():
        return env
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def set_env_value(path, key, value):
    """Écrit CLE=valeur dans le fichier .env (remplace la ligne existante), droits 600. N'affiche rien."""
    import os
    p = Path(path)
    lignes = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    nouvelles, vu = [], False
    for ligne in lignes:
        if ligne.split("=", 1)[0].strip() == key:
            nouvelles.append(f"{key}={value}")
            vu = True
        else:
            nouvelles.append(ligne)
    if not vu:
        nouvelles.append(f"{key}={value}")
    p.write_text("\n".join(nouvelles) + "\n", encoding="utf-8")
    os.chmod(p, 0o600)


def load_config(path):
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Fichier de réglages introuvable : {p} (copier config.example.yml)")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"config.yml illisible : {exc}") from exc
    cfg = _merge(copy.deepcopy(DEFAULTS), raw)
    validate(cfg)
    return cfg


def validate(cfg):
    r = cfg["recherche"]
    if not r["intitules"]:
        raise ConfigError("recherche.intitules est vide")
    if not r["lieux"]:
        raise ConfigError("recherche.lieux est vide")
    if not isinstance(r["rayon_km"], int) or r["rayon_km"] <= 0:
        raise ConfigError("recherche.rayon_km doit être un entier positif")
    if r["contrats"] not in CONTRATS:
        raise ConfigError(f"recherche.contrats doit être parmi {sorted(CONTRATS)}")
    if r["teletravail"] not in TELETRAVAIL:
        raise ConfigError(f"recherche.teletravail doit être parmi {sorted(TELETRAVAIL)}")
    pr = cfg["preparation"]
    if not 0 <= pr["seuil"] <= 100 or pr["max_par_jour"] < 0:
        raise ConfigError("preparation.seuil doit être entre 0 et 100 et max_par_jour >= 0")
    if not isinstance(cfg["relances"]["delai_jours"], int) or not 1 <= cfg["relances"]["delai_jours"] <= 120:
        raise ConfigError("relances.delai_jours doit être un entier entre 1 et 120")
    if not isinstance(cfg["sauvegarde"]["garder"], int) or not 1 <= cfg["sauvegarde"]["garder"] <= 365:
        raise ConfigError("sauvegarde.garder doit être un entier entre 1 et 365")
    en = cfg["entreprises"]
    if not isinstance(en["metiers"], dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in en["metiers"].items()):
        raise ConfigError("entreprises.metiers doit être une table {code ROME: libellé}")
    if not isinstance(en["distance_km"], int) or not 1 <= en["distance_km"] <= 100:
        raise ConfigError("entreprises.distance_km doit être un entier entre 1 et 100")
    if not isinstance(en["max_resultats"], int) or not 1 <= en["max_resultats"] <= 50:
        raise ConfigError("entreprises.max_resultats doit être un entier entre 1 et 50")
    am = cfg["alertes_mail"]
    if not isinstance(am, dict):
        raise ConfigError("alertes_mail doit être une table")
    if "port" in am and (not isinstance(am["port"], int) or not 1 <= am["port"] <= 65535):
        raise ConfigError("alertes_mail.port doit être un entier entre 1 et 65535")
    if "max_mails" in am and (not isinstance(am["max_mails"], int) or not 1 <= am["max_mails"] <= 500):
        raise ConfigError("alertes_mail.max_mails doit être un entier entre 1 et 500")
    w = cfg["web"]
    if not isinstance(w["port"], int) or not 1024 <= w["port"] <= 65535:
        raise ConfigError("web.port doit être un entier entre 1024 et 65535")
    if cfg["scoring"]["offres_max_par_jour"] < 1:
        raise ConfigError("scoring.offres_max_par_jour doit être >= 1")
