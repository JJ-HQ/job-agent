import argparse
import functools
import logging
import os
import sys
from pathlib import Path

from . import notify, redaction, sauvegarde, scoring
from .check import run_checks
from .config import load_config, load_env
from . import errors
from .errors import ConfigError
from .run import run
from .sources import SOURCES
from .store import STATUTS, Store

ROOT = Path.cwd()


def _paths(args):
    data = Path(os.environ.get("JOBAGENT_DATA", ROOT / "data"))
    return Path(args.config), Path(args.env), data / "jobs.db", data / "cv.txt"


def _load(args):
    config_path, env_path, db_path, cv_path = _paths(args)
    env = {**load_env(env_path), **{k: v for k, v in os.environ.items() if k.isupper()}}
    return load_config(config_path), env, db_path, cv_path


def cmd_run(args):
    cfg, env, db_path, cv_path = _load(args)
    store = Store(db_path)
    cv = cv_path.read_text(encoding="utf-8") if cv_path.exists() else ""
    score_fn = functools.partial(scoring.score_offer, scoring_cfg=cfg["scoring"]) if cfg["scoring"]["modele"] else None
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    send_fn = functools.partial(notify.send_telegram, token, chat) if token and chat else None
    hc = env.get("HEALTHCHECK_URL")
    ping_fn = functools.partial(notify.ping_healthcheck, hc) if hc else None
    try:
        result = run(cfg, env, store, score_fn=score_fn, send_fn=send_fn, ping_fn=ping_fn, cv_text=cv)
    except Exception:
        if ping_fn:
            ping_fn(False)
        raise
    print(result["summary"])
    print(f"\n[{result['found']} trouvée(s), {result['new']} nouvelle(s), {result['scored']} scorée(s)]")
    try:  # la préparation des brouillons ne doit jamais faire échouer la recherche du matin
        n = redaction.preparer_auto(store, cv, cfg)
        if n:
            print(f"[{n} brouillon(s) de candidature préparé(s)]")
    except Exception as exc:
        print(f"[préparation des brouillons interrompue : {type(exc).__name__}]")
    try:  # copie quotidienne de la base : jamais bloquante non plus
        copie = sauvegarde.sauvegarder(db_path, cfg["sauvegarde"]["garder"])
        if copie:
            print(f"[base copiée : {copie.name}]")
    except Exception as exc:
        print(f"[copie de la base impossible : {type(exc).__name__}]")
    return 0 if result["ok"] else 1


def cmd_sauvegarder(args):
    cfg, _env, db_path, _cv = _load(args)
    copie = sauvegarde.sauvegarder(db_path, cfg["sauvegarde"]["garder"])
    print(f"Base copiée : {copie}" if copie else "Aucune base à copier.")
    return 0


def cmd_check(args):
    cfg, env, _, cv_path = _load(args)
    results = run_checks(cfg, env, cv_path)
    for label, ok, detail in results:
        print(f"{'OK ' if ok else 'KO '} {label}" + (f" — {detail}" if detail else ""))
    required_ko = [r for r in results if not r[1] and not r[0].startswith("healthchecks")]
    return 1 if required_ko else 0


def _telegram(env):
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        raise ConfigError("TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID manquant dans .env")
    return functools.partial(notify.send_telegram, token, chat)


def cmd_test_telegram(args):
    _, env, _, _ = _load(args)
    from .util import redact, secrets_from
    try:
        _telegram(env)("job-agent : message de test.")
    except Exception as exc:
        print("Échec :", redact(exc, secrets_from(env)))
        return 1
    print("Message de test envoyé.")
    return 0


def cmd_resume(args):
    """Renvoie le résumé des offres vues ces N derniers jours (utile si l'envoi a échoué)."""
    from datetime import timedelta
    from .util import iso, redact, secrets_from, utcnow
    cfg, env, db_path, _ = _load(args)
    now = utcnow()
    rows = Store(db_path).since(iso(now - timedelta(days=args.jours)))
    text = notify.format_summary(now.strftime("%d/%m/%Y"), rows, cfg["resume"]["meilleures_offres"],
                                 cfg["resume"]["score_minimum"], {}, [])
    print(text)
    try:
        _telegram(env)(text)
    except Exception as exc:
        print("\nÉchec d'envoi :", redact(exc, secrets_from(env)))
        return 1
    print("\nRésumé envoyé.")
    return 0


def cmd_nettoyer(args):
    """Écarte (statut « écartée ») les offres enregistrées qui ne respectent plus les règles de titre."""
    cfg, _, db_path, _ = _load(args)
    from .filtre import title_ok
    store = Store(db_path)
    removed = [r for r in store.nouvelles() if not title_ok(r["title"], cfg["recherche"])]
    for r in removed:
        store.set_statut(r["id"], "écartée")
        if args.verbose:
            print(f"écartée : {r['title']} — {r['company']}")
    print(f"{len(removed)} offre(s) écartée(s).")
    return 0


def cmd_sources(args):
    cfg, env, db_path, _ = _load(args)
    status = Store(db_path).sources_status()
    print(f"{'source':<16}{'activée':<9}{'clé':<8}{'dernier succès':<22}{'dernière erreur'}")
    for name, enabled in cfg["sources"].items():
        module = SOURCES.get(name)
        key = "—" if not module else ("oui" if all(env.get(v) for v in module.ENV) else "NON")
        s = status.get(name, {})
        ok_at = f"{s['last_ok_at']} ({s['last_count']})" if s.get("last_ok_at") else "—"
        err = f"{s['last_error_at']} {s['last_error']}" if s.get("last_error_at") else "—"
        print(f"{name:<16}{'oui' if enabled else 'non':<9}{key:<8}{ok_at:<22}{err}")
    return 0


def cmd_mail(args):
    """Lit la boîte d'alertes (lecture seule) et montre ce qui serait importé, sans rien enregistrer."""
    from .sources import mail_alertes
    from .util import redact, secrets_from
    cfg, env, _, _ = _load(args)
    missing = [v for v in mail_alertes.ENV if not env.get(v)]
    if missing:
        print("Réglage manquant dans .env : " + ", ".join(missing), file=sys.stderr)
        return 2
    try:
        for ligne in mail_alertes.diagnostic(cfg, env):
            print(ligne)
    except errors.SourceError as exc:
        print(redact(exc, secrets_from(env)), file=sys.stderr)
        return 1
    return 0


def cmd_statut(args):
    _, _, db_path, _ = _load(args)
    try:
        found = Store(db_path).set_statut(args.id, args.statut)
    except ValueError as exc:
        print(exc)
        return 2
    print("Statut mis à jour." if found else "Offre introuvable.")
    return 0 if found else 1


def cmd_liste(args):
    _, _, db_path, _ = _load(args)
    for r in Store(db_path).latest(args.n):
        score = "—" if r["score"] is None else r["score"]
        print(f"#{r['id']:<5}{str(score):>4}  {r['statut']:<12}{r['title']} — {r['company']} ({r['location'] or '?'})")
    return 0


def cmd_preparer(args):
    """Prépare un brouillon pour une offre (ID), ou les meilleures offres sans brouillon (--auto)."""
    cfg, _, db_path, cv_path = _load(args)
    store = Store(db_path)
    cv = cv_path.read_text(encoding="utf-8") if cv_path.exists() else ""
    try:
        if args.auto:
            print(f"{redaction.preparer_auto(store, cv, cfg)} brouillon(s) préparé(s).")
            return 0
        if args.id is None:
            print("Indiquer un identifiant d'offre ou --auto.", file=sys.stderr)
            return 2
        version = redaction.preparer(store, args.id, cv, cfg["scoring"])
    except errors.ScoreError as exc:
        print(f"Échec : {exc}", file=sys.stderr)
        return 1
    print(f"Brouillon enregistré (version {version}) : à relire sur la page web.")
    return 0


def cmd_web(args):
    """Lance la page web (service systemd). Refuse de démarrer sans mot de passe défini."""
    from . import auth, web
    cfg, env, db_path, cv_path = _load(args)
    if not env.get("WEB_PASSWORD_HASH"):
        print("Aucun mot de passe : lancer d'abord « python -m jobagent web-password ».", file=sys.stderr)
        return 2
    Store(db_path).close()  # crée/migre la base avant d'écouter
    secret = auth.load_secret(db_path.parent / "web_secret")
    app = web.App(cfg, env, db_path, secret, cv_path=cv_path)
    w = cfg["web"]
    logging.getLogger("jobagent.web").info("page web sur %s:%s", w["hote"], w["port"])
    web.serve(app, w["hote"], w["port"])
    return 0


def cmd_web_password(args):
    """Définit le mot de passe de la page web (saisie masquée). Seule l'empreinte est enregistrée dans .env."""
    import getpass
    from . import auth
    from .config import set_env_value
    _, env_path, _, _ = _paths(args)
    un = getpass.getpass("Nouveau mot de passe (12 caractères minimum, saisie masquée) : ")
    if un != getpass.getpass("Confirmer : "):
        print("Les deux saisies diffèrent : rien modifié.", file=sys.stderr)
        return 1
    try:
        empreinte = auth.hash_password(un)
    except ValueError as exc:
        print(f"{exc} : rien modifié.", file=sys.stderr)
        return 1
    set_env_value(env_path, "WEB_PASSWORD_HASH", empreinte)
    print("Mot de passe enregistré (empreinte seulement). Redémarrer le service : systemctl restart jobagent-web")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="jobagent")
    parser.add_argument("--config", default="config.yml")
    parser.add_argument("--env", default=".env")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="recherche, score, résumé Telegram").set_defaults(fn=cmd_run)
    sub.add_parser("sauvegarder", help="copie la base dans data/sauvegardes/").set_defaults(fn=cmd_sauvegarder)
    sub.add_parser("check", help="vérifie l'installation").set_defaults(fn=cmd_check)
    sub.add_parser("mail", help="lit la boîte d'alertes (lecture seule), sans rien enregistrer").set_defaults(fn=cmd_mail)
    sub.add_parser("sources", help="état et clés des sources").set_defaults(fn=cmd_sources)
    p = sub.add_parser("nettoyer", help="écarte les offres enregistrées hors règles de titre")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_nettoyer)
    sub.add_parser("test-telegram", help="envoie un message de test").set_defaults(fn=cmd_test_telegram)
    p = sub.add_parser("resume", help="renvoie le résumé des offres récentes")
    p.add_argument("--jours", type=int, default=2)
    p.set_defaults(fn=cmd_resume)
    p = sub.add_parser("statut", help="change le statut d'une offre")
    p.add_argument("id", type=int)
    p.add_argument("statut", choices=STATUTS)
    p.set_defaults(fn=cmd_statut)
    p = sub.add_parser("preparer", help="prépare un brouillon de candidature (ID d'offre, ou --auto)")
    p.add_argument("id", type=int, nargs="?")
    p.add_argument("--auto", action="store_true")
    p.set_defaults(fn=cmd_preparer)
    sub.add_parser("web", help="lance la page web (phase 2a)").set_defaults(fn=cmd_web)
    sub.add_parser("web-password", help="définit le mot de passe de la page web").set_defaults(fn=cmd_web_password)
    p = sub.add_parser("liste", help="dernières offres enregistrées")
    p.add_argument("-n", type=int, default=15)
    p.set_defaults(fn=cmd_liste)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"Configuration : {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
