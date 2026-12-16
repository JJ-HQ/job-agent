"""Page web de consultation (phase 2a) : offres, fiche, statuts, état du système.

Serveur HTTP de la bibliothèque standard, protégé par mot de passe, pensé pour rester derrière le reverse-proxy
local (jamais exposé sur Internet). Lecture et changement de statut seulement : aucune clé n'est affichée ni modifiable.
"""
import html
import json
import logging
import threading
import time
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import requests

import re

from . import auth, redaction
from .errors import ScoreError, SourceError
from .sources import bonne_boite
from .scoring import ollama_chat
from .store import STATUTS, SUIVIS, Store
from .util import iso, parse_dt, utcnow

log = logging.getLogger("jobagent.web")
Reponse = namedtuple("Reponse", "status headers body")
COOKIE = "jobagent_session"
PAR_PAGE = 50
CORPS_MAX = 60_000
LIMITES = {"objet": 200, "lettre": 4000, "mail": 2000, "points_cv": 3000, "questions": 3500}

CSS = """
:root{--bg:#f6f6f4;--fg:#1d1d1b;--mut:#6b6b66;--card:#fff;--line:#deded8;--acc:#b8860b;--ok:#2e7d32;--mid:#b26a00;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--fg:#ececE6;--mut:#9a9a92;--card:#1f1f1c;--line:#34342f;--acc:#e0b83c;--ok:#6fbf73;--mid:#e0a040;--bad:#ef7b72}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
header{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;padding:.7rem 1rem;border-bottom:1px solid var(--line);background:var(--card)}
header b{color:var(--acc)}nav{display:flex;gap:.9rem;flex:1;flex-wrap:wrap}nav a{color:var(--mut);text-decoration:none;padding:.2rem 0}
nav a.on{color:var(--fg);border-bottom:2px solid var(--acc)}main{max-width:62rem;margin:0 auto;padding:1rem}
h1{font-size:1.3rem;margin:.2rem 0 1rem}h2{font-size:1.05rem;margin:1.4rem 0 .5rem}
.carte{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.7rem .9rem;margin:.5rem 0;display:flex;gap:.8rem;align-items:flex-start}
.carte a.t{color:var(--fg);font-weight:600;text-decoration:none}.carte a.t:hover{text-decoration:underline}
.sc{min-width:2.6rem;text-align:center;font-weight:700;border-radius:8px;padding:.15rem .3rem;border:1px solid var(--line)}
.sc.h{color:var(--ok)}.sc.m{color:var(--mid)}.sc.b{color:var(--bad)}.sc.n{color:var(--mut)}
.mut{color:var(--mut);font-size:.9rem}.tag{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:0 .5rem;font-size:.8rem;color:var(--mut);margin-right:.3rem}
form.f{display:flex;gap:.5rem;flex-wrap:wrap;margin:.6rem 0}input,select,button{font:inherit;padding:.4rem .6rem;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
button{cursor:pointer}button.p{background:var(--acc);color:#111;border-color:var(--acc)}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:.35rem .5rem;border-bottom:1px solid var(--line);vertical-align:top;font-size:.92rem}
.desc{white-space:pre-wrap;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.8rem}
.actions{display:flex;gap:.4rem;flex-wrap:wrap;margin:.6rem 0}.err{color:var(--bad)}.ok{color:var(--ok)}
textarea{width:100%;font:inherit;padding:.5rem;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
label{display:block;margin:.7rem 0 .2rem;font-weight:600}.warn{border:1px solid var(--bad);border-radius:8px;padding:.5rem .8rem;color:var(--bad);margin:.6rem 0}
.pag{display:flex;gap:1rem;margin:1rem 0}ul.pts{margin:.2rem 0 .6rem 1.1rem;padding:0}
"""

CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"


def e(texte):
    return html.escape(str(texte if texte is not None else ""), quote=True)


def quand(iso_text):
    dt = parse_dt(iso_text)
    if not dt:
        return "—"
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo("Europe/Paris"))
    except Exception:  # fuseau absent : on reste en UTC
        pass
    return dt.strftime("%d/%m %H:%M")


def lien_sur(url):
    """Un lien n'est cliquable que s'il est en http(s) (jamais javascript: ni data:)."""
    return url if (url or "").lower().startswith(("http://", "https://")) else None


def badge_score(score):
    if score is None:
        return '<span class="sc n" title="pas encore scorée">—</span>'
    classe = "h" if score >= 70 else "m" if score >= 50 else "b"
    return f'<span class="sc {classe}">{int(score)}</span>'


def ollama_ping(url):
    try:
        return requests.get(url.rstrip("/") + "/api/tags", timeout=2).status_code == 200
    except requests.RequestException:
        return False


class App:
    def __init__(self, cfg, env, db_path, secret, now=time.time, ping=ollama_ping, cv_path=None, chat=ollama_chat, lancer=None,
                 post=requests.post, get=requests.get):
        self.post, self.get, self.derniere_recherche = post, get, 0.0
        self.cfg, self.env, self.db_path, self.now, self.ping = cfg, env, db_path, now, ping
        self.cv_path, self.chat = cv_path, chat
        self.lancer = lancer or (lambda travail: threading.Thread(target=travail, daemon=True).start())
        self.verrou, self.en_cours, self.echecs = threading.Lock(), set(), {}
        heures = cfg.get("web", {}).get("session_heures", 12)
        self.sessions = auth.Sessions(secret, int(heures * 3600))
        self.limiteur = auth.Limiteur()
        self.mdp_hash = env.get("WEB_PASSWORD_HASH", "")

    # --- gabarit ---------------------------------------------------------
    def page(self, titre, corps, actif="", nonce=None, status=200, extra_headers=()):
        nav = "".join(
            f'<a href="{href}"{" class=on" if actif == cle else ""}>{e(nom)}</a>'
            for cle, href, nom in (("traiter", "/", "À traiter"), ("offres", "/offres", "Toutes les offres"),
                                   ("candidatures", "/candidatures", "Candidatures"), ("entreprises", "/entreprises", "Entreprises"),
                                   ("groupes", "/groupes", "Par source / société"), ("systeme", "/systeme", "Système")))
        sortie = ""
        if nonce:
            sortie = (f'<form method="post" action="/logout"><input type="hidden" name="csrf" '
                      f'value="{self.sessions.csrf(nonce)}"><button>Déconnexion</button></form>')
        entete = f"<header><b>job-agent</b><nav>{nav}</nav>{sortie}</header>" if nonce else ""
        doc = (f'<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" '
               f'content="width=device-width,initial-scale=1"><title>{e(titre)} · job-agent</title>'
               f"<style>{CSS}</style></head><body>{entete}<main><h1>{e(titre)}</h1>{corps}</main></body></html>")
        return Reponse(status, [("Content-Type", "text/html; charset=utf-8"), *extra_headers], doc.encode("utf-8"))

    def redirige(self, chemin, extra_headers=()):
        return Reponse(303, [("Location", chemin), *extra_headers], b"")

    # --- pages -----------------------------------------------------------
    def carte(self, o):
        lien = f'<a class="t" href="/offre/{o["id"]}">{e(o["title"])}</a>'
        meta = " · ".join(e(x) for x in (o["company"], o["location"]) if x)
        tags = "".join(f'<span class="tag">{e(t)}</span>' for t in (
            o["statut"], o["contract"] if o["contract"] != "inconnu" else None,
            "télétravail" if o["remote"] == "oui" else None, o["source"]) if t)
        pourquoi = f'<div class="mut">{e(o["pourquoi"])}</div>' if o.get("pourquoi") else ""
        return (f'<div class="carte">{badge_score(o["score"])}<div>{lien}<div class="mut">{meta}</div>'
                f'{pourquoi}<div>{tags}<span class="mut">vue le {quand(o["first_seen_at"])}</span></div></div></div>')

    def page_traiter(self, store, nonce):
        seuil = self.cfg["resume"]["score_minimum"]
        a_voir, sans = store.a_traiter(seuil), store.sans_score()
        delai = self.cfg.get("relances", {}).get("delai_jours", 10)
        relances = store.relances(delai)
        corps = ""
        if relances:
            corps += (f'<h2>À relancer ({len(relances)})</h2><p class="mut">Postulé il y a au moins {delai} jours, sans réponse '
                      f'enregistrée. Après la relance, note-la sur la fiche ; sans suite, passe l\'offre en « sans suite ».</p>'
                      + "".join(f'<div class="carte"><span class="sc b" title="jours depuis la candidature">{o["jours"]} j</span><div>'
                                f'<a class="t" href="/offre/{o["id"]}">{e(o["title"])}</a>'
                                f'<div class="mut">{e(o["company"])} · postulé le {quand(o["statut_le"])}</div></div></div>'
                                for o in relances))
        corps += f'<p class="mut">Offres au-dessus de {seuil}/100, pas encore écartées ni postulées.</p>'
        corps += "".join(self.carte(o) for o in a_voir) or '<p class="mut">Rien à traiter pour le moment.</p>'
        if sans:
            corps += "<h2>Sans score (modèle indisponible ou pas encore passé)</h2>" + "".join(self.carte(o) for o in sans)
        return self.page("À traiter", corps, "traiter", nonce)

    def page_offres(self, store, nonce, q):
        statut = q.get("statut") if q.get("statut") in STATUTS else None
        source = q.get("source") or None
        societe = (q.get("societe") or "").strip()[:120] or None
        texte = (q.get("q") or "").strip()[:80] or None
        try:
            minimum = int(q["min"]) if q.get("min") not in (None, "") else None
            page = max(1, int(q.get("page", 1)))
        except ValueError:
            minimum, page = None, 1
        lignes, total = store.rechercher(statut, minimum, source, texte, PAR_PAGE, (page - 1) * PAR_PAGE, societe)
        opt_statut = '<option value="">Tous les statuts</option>' + "".join(
            f'<option{" selected" if s == statut else ""}>{e(s)}</option>' for s in STATUTS)
        opt_source = '<option value="">Toutes les sources</option>' + "".join(
            f'<option{" selected" if s == source else ""}>{e(s)}</option>' for s in store.sources_connues())
        form = (f'<form class="f" method="get" action="/offres"><input name="q" placeholder="mot, entreprise, ville" '
                f'value="{e(texte or "")}"><select name="statut">{opt_statut}</select><select name="source">{opt_source}</select>'
                f'<input name="min" type="number" min="0" max="100" placeholder="score min" style="width:7rem" '
                f'value="{"" if minimum is None else minimum}"><button class="p">Filtrer</button></form>')
        base = {"q": texte or "", "statut": statut or "", "source": source or "", "societe": societe or "",
                "min": "" if minimum is None else minimum}

        def lien_page(n, libelle):
            params = "&".join(f"{k}={e(v)}" for k, v in {**base, "page": n}.items() if v != "")
            return f'<a href="/offres?{params}">{libelle}</a>'
        pag = ""
        if page > 1:
            pag += lien_page(page - 1, "← Précédentes")
        if page * PAR_PAGE < total:
            pag += lien_page(page + 1, "Suivantes →")
        filtre_societe = (f'<p class="mut">Société : <b>{e(societe)}</b> · <a href="/offres">retirer le filtre</a></p>'
                          if societe else "")
        corps = form + filtre_societe + f'<p class="mut">{total} offre(s)</p>' + "".join(self.carte(o) for o in lignes)
        corps += f'<div class="pag">{pag}</div>' if pag else ""
        return self.page("Toutes les offres", corps, "offres", nonce)

    def lire_cv(self):
        try:
            return self.cv_path.read_text(encoding="utf-8") if self.cv_path else ""
        except OSError:
            return ""

    def lancer_preparation(self, offre_id):
        """Démarre la rédaction en tâche de fond (une seule à la fois : le modèle tourne sur processeur)."""
        if not self.cfg["scoring"].get("modele"):
            return "Aucun modèle n'est réglé (scoring.modele)."
        with self.verrou:
            if self.en_cours:
                return "Une préparation est déjà en cours : attendre sa fin (2 à 4 minutes)."
            self.en_cours.add(offre_id)
            self.echecs.pop(offre_id, None)

        def travail():
            store = Store(self.db_path)
            try:
                redaction.preparer(store, offre_id, self.lire_cv(), self.cfg["scoring"], self.chat)
            except ScoreError as exc:
                self.echecs[offre_id] = str(exc)[:200]
            except Exception as exc:  # jamais de détail technique ni de secret dans la page
                self.echecs[offre_id] = f"erreur inattendue ({type(exc).__name__})"
                log.exception("préparation du brouillon %s", offre_id)
            finally:
                store.close()
                with self.verrou:
                    self.en_cours.discard(offre_id)
        self.lancer(travail)
        return ""

    def section_candidature(self, store, o, csrf, version):
        action = f"/offre/{o['id']}"
        entete = ("<h2>Candidature</h2><p class=\"mut\">Brouillon écrit par le modèle local à partir de ton CV : "
                  "<b>relis chaque phrase et chaque fait avant d'envoyer</b>. Rien n'est envoyé depuis cette page.</p>")
        if o["id"] in self.en_cours:
            return entete + "<p>⏳ Préparation en cours (2 à 4 minutes). Recharge la page dans un moment.</p>"
        erreur = self.echecs.get(o["id"])
        message = f'<p class="err">La dernière préparation a échoué : {e(erreur)}</p>' if erreur else ""
        b = store.brouillon(o["id"], version)
        bouton = (f'<form method="post" action="{action}/preparer"><input type="hidden" name="csrf" value="{csrf}">'
                  f'<button class="p">{"Régénérer une version" if b else "Préparer la candidature"}</button></form>')
        if not b:
            return entete + message + f'<p class="mut">Aucun brouillon pour cette offre.</p>{bouton}'
        warn = ""
        if b["avertissements"]:
            warn = ('<div class="warn"><b>Points à vérifier :</b><ul class=pts>' + "".join(
                f"<li>{e(l)}</li>" for l in b["avertissements"].splitlines() if l.strip()) + "</ul></div>")

        def champ(nom, libelle, lignes):
            return (f'<label for="{nom}">{e(libelle)}</label><textarea id="{nom}" name="{nom}" rows="{lignes}" '
                    f'maxlength="{LIMITES[nom]}">{e(b[nom])}</textarea>')
        versions = " · ".join(
            (f'<b>v{v["version"]}</b>' if v["version"] == b["version"] else f'<a href="/offre/{o["id"]}?v={v["version"]}">v{v["version"]}</a>')
            + (" (modifiée)" if v["edite"] else "") + f' {quand(v["cree_le"])}' for v in store.versions_brouillon(o["id"]))
        formulaire = (f'<form method="post" action="{action}/brouillon"><input type="hidden" name="csrf" value="{csrf}">'
                      f'<label for="objet">Objet du courriel</label><input id="objet" name="objet" maxlength="{LIMITES["objet"]}" '
                      f'style="width:100%" value="{e(b["objet"])}">'
                      + champ("lettre", "Lettre de motivation", 14) + champ("mail", "Courriel d'accompagnement", 7)
                      + champ("points_cv", "Points du CV à mettre en avant", 6) + champ("questions", "Questions probables d'entretien", 9)
                      + '<div class="actions"><button class="p">Enregistrer une nouvelle version</button></div></form>')
        telecharger = f'<a href="/offre/{o["id"]}/brouillon.txt?v={b["version"]}">Télécharger cette version (.txt)</a>'
        return (entete + message + warn + f'<p class="mut">Versions : {versions}</p>' + formulaire
                + f"<p>{telecharger}</p>" + bouton)

    def texte_brouillon(self, o, b):
        return (f"Offre : {o['title']} — {o['company']}\n{o['url']}\n\nOBJET : {b['objet']}\n\n--- LETTRE ---\n{b['lettre']}\n\n"
                f"--- COURRIEL ---\n{b['mail']}\n\n--- POINTS DU CV ---\n{b['points_cv']}\n\n--- QUESTIONS ---\n{b['questions']}\n")

    def page_offre(self, store, nonce, offre_id, message="", version=None):
        o = store.get(offre_id)
        if not o:
            return self.page("Offre introuvable", '<p><a href="/">Retour</a></p>', "", nonce, 404)
        try:
            detail = json.loads(o.get("details_json") or "{}")
        except ValueError:
            detail = {}

        def liste(titre, items):
            if not items:
                return ""
            return f"<h2>{e(titre)}</h2><ul class=pts>" + "".join(f"<li>{e(i)}</li>" for i in items) + "</ul>"
        url = lien_sur(o["url"])
        libelle_lien = "Fiche de l'entreprise" if o["source"] == "labonneboite" else "Ouvrir l'offre d'origine"
        voir = f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">{libelle_lien}</a>' if url else ""
        csrf = self.sessions.csrf(nonce)
        boutons = "".join(
            f'<button name="statut" value="{e(st)}"{" class=p" if st == o["statut"] else ""}>{e(lib)}</button>'
            for st, lib in (("vue", "vue"), ("intéressante", "intéressante"), ("écartée", "écartée"),
                            ("postulée", "J'ai postulé"), ("réponse", "réponse reçue"),
                            ("sans suite", "sans suite"), ("refusée", "refusée"), ("nouvelle", "remettre à nouvelle")))
        formulaire = (f'<form method="post" action="/offre/{o["id"]}/statut"><input type="hidden" name="csrf" value="{csrf}">'
                      f'<input name="note" maxlength="300" style="width:100%;max-width:34rem" '
                      f'placeholder="Note facultative : comment, à qui, avec quel document…"><div class="actions">{boutons}</div></form>')
        hist = store.historique(o["id"])
        histo = ("<h2>Historique</h2><table>" + "".join(
            f'<tr><td>{quand(h["quand"])}</td><td>{e(h["statut"])}</td><td>{e(h["note"] or "")}</td></tr>' for h in hist)
            + "</table>") if hist else ""
        infos = " · ".join(e(x) for x in (o["company"], o["location"], o["contract"] if o["contract"] != "inconnu" else None,
                                          o["salary_text"], f"publiée le {quand(o['published_at'])}" if o["published_at"] else None) if x)
        score = badge_score(o["score"])
        corps = (f'<p><a href="/">← Retour</a></p><div class="carte">{score}<div>{infos}<div class="mut">'
                 f'Source : {e(o["source"])} · vue le {quand(o["first_seen_at"])} · statut : <b>{e(o["statut"])}</b></div></div></div>'
                 f'{"<p class=ok>" + e(message) + "</p>" if message else ""}'
                 f'{formulaire}<p>{voir}</p>')
        if o.get("pourquoi"):
            corps += f"<h2>Avis du modèle</h2><p>{e(o['pourquoi'])}</p>"
        corps += liste("Points forts", detail.get("points_forts")) + liste("Manques", detail.get("manques"))
        if o.get("erreur"):
            corps += f'<p class="err">Dernière erreur de score : {e(o["erreur"])}</p>'
        corps += self.section_candidature(store, o, csrf, version) + histo
        corps += f'<h2>Description</h2><div class="desc">{e(o["description"] or "Aucune description.")}</div>'
        return self.page(o["title"], corps, "", nonce)

    def page_candidatures(self, store, nonce):
        lignes = ""
        for o in store.candidatures():
            note = " · ".join(e(x) for x in (o.get("note_postule"), o.get("note_reponse")) if x)
            lignes += (f'<tr><td>{quand(o["postule_le"]) if o.get("postule_le") else "—"}</td>'
                       f'<td><a href="/offre/{o["id"]}">{e(o["title"])}</a><div class="mut">{e(o["company"])}</div></td>'
                       f'<td><span class="tag">{e(o["statut"])}</span></td><td>{note}</td></tr>')
        vide = '<p class="mut">Aucune candidature enregistrée. Sur une fiche, le bouton « J\'ai postulé » en crée une.</p>'
        corps = ('<p class="mut">Tout ce qui a été marqué « J\'ai postulé », avec la date, ta note et la réponse reçue.</p>'
                 + (f"<table><tr><th>Postulé le</th><th>Offre</th><th>Statut</th><th>Notes</th></tr>{lignes}</table>" if lignes else vide))
        return self.page("Candidatures", corps, "candidatures", nonce)

    # --- entreprises qui recrutent (La Bonne Boîte) -----------------------
    def lieux_connus(self):
        r, communes = self.cfg.get("recherche", {}), self.cfg.get("recherche", {}).get("communes_insee", {})
        return [(nom, communes[nom]) for nom in r.get("lieux", []) if nom in communes]

    def page_entreprises(self, nonce, resultats=None, erreur="", saisie=None, status=200):
        saisie = saisie or {}
        en = {"metiers": {}, "distance_km": 30, **self.cfg.get("entreprises", {})}
        csrf = self.sessions.csrf(nonce)
        opt_metier = "".join(f'<option value="{e(c)}"{" selected" if c == saisie.get("rome") else ""}>{e(c)} — {e(n)}</option>'
                             for c, n in en["metiers"].items())
        opt_lieu = "".join(f'<option value="{e(c)}"{" selected" if c == saisie.get("commune") else ""}>{e(n)} ({e(c)})</option>'
                           for n, c in self.lieux_connus())
        form = (f'<form class="f" method="post" action="/entreprises"><input type="hidden" name="csrf" value="{csrf}">'
                + (f'<select name="rome_liste" aria-label="Métier">{opt_metier}</select>' if opt_metier else "")
                + f'<input name="rome" maxlength="5" size="7" placeholder="code ROME" value="{e(saisie.get("rome_libre", ""))}" '
                  f'title="ex. I1401 ; remplace le métier de la liste s\'il est rempli">'
                + (f'<select name="commune_liste" aria-label="Lieu">{opt_lieu}</select>' if opt_lieu else "")
                + f'<input name="commune" maxlength="5" size="7" placeholder="code INSEE" value="{e(saisie.get("commune_libre", ""))}" '
                  f'title="5 chiffres ; remplace le lieu de la liste s\'il est rempli">'
                + f'<input name="distance" type="number" min="1" max="100" style="width:6rem" '
                  f'value="{e(saisie.get("distance", en["distance_km"]))}" aria-label="Distance en km">'
                + '<button class="p">Chercher</button></form>')
        corps = ('<p class="mut">Entreprises qui embauchent souvent sans publier d\'annonce (La Bonne Boîte, France Travail). '
                 'La recherche ne part que lorsque tu cliques sur « Chercher » ; rien n\'est enregistré tant que tu ne choisis pas '
                 'une entreprise. Le potentiel (0 à 100) estime la probabilité d\'embauche dans les 6 mois : '
                 'il est souvent bas, même pour de bons candidats.</p>' + form)
        if erreur:
            corps += f'<p class="err">{e(erreur)}</p>'
        if resultats is not None:
            corps += (f'<p class="mut">{len(resultats)} entreprise(s), triées par potentiel d\'embauche.</p>'
                      if resultats else '<p class="mut">Aucune entreprise trouvée pour ce métier et ce lieu.</p>')
            for x in resultats:
                champs = "".join(f'<input type="hidden" name="{k}" value="{e(v)}">' for k, v in (
                    ("siret", x["siret"]), ("nom", x["nom"]), ("ville", x["ville"]), ("secteur", x["secteur"]),
                    ("effectif", x["effectif"]), ("rome", saisie.get("rome", ""))))
                pot = badge_score(None if x["potentiel"] is None else round(x["potentiel"]))
                corps += (f'<div class="carte">{pot}<div><b>{e(x["nom"])}</b>'
                          f'<div class="mut">{e(x["ville"])} · {e(x["effectif"])} · {e(x["secteur"])}</div>'
                          f'<div>{"<span class=tag>fort potentiel</span>" if x["fort"] else ""}'
                          f'<a href="{e(x["url"])}" target="_blank" rel="noopener noreferrer">Fiche de l\'entreprise</a></div>'
                          f'<form method="post" action="/entreprises/spontanee"><input type="hidden" name="csrf" value="{csrf}">'
                          f'{champs}<button>Candidature spontanée</button></form></div></div>')
        return self.page("Entreprises qui recrutent", corps, "entreprises", nonce, status)

    def recherche_entreprises(self, formulaire, nonce):
        en = {"metiers": {}, "distance_km": 30, "max_resultats": 25, **self.cfg.get("entreprises", {})}
        rome = (formulaire.get("rome") or formulaire.get("rome_liste") or "").strip().upper()
        commune = (formulaire.get("commune") or formulaire.get("commune_liste") or "").strip().upper()
        saisie = {"rome": rome, "commune": commune, "distance": formulaire.get("distance", ""),
                  "rome_libre": formulaire.get("rome", ""), "commune_libre": formulaire.get("commune", "")}
        try:
            distance = int(formulaire.get("distance") or en["distance_km"])
        except ValueError:
            return self.page_entreprises(nonce, erreur="Distance invalide.", saisie=saisie, status=400)
        if not (self.env.get("FRANCE_TRAVAIL_CLIENT_ID") and self.env.get("FRANCE_TRAVAIL_CLIENT_SECRET")):
            return self.page_entreprises(nonce, erreur="Identifiants France Travail absents du fichier .env.", saisie=saisie, status=400)
        with self.verrou:
            maintenant = self.now()
            if maintenant - self.derniere_recherche < 3:
                return self.page_entreprises(nonce, erreur="Une recherche vient de partir : patienter quelques secondes.",
                                             saisie=saisie, status=429)
            self.derniere_recherche = maintenant
        try:
            resultats = bonne_boite.chercher(rome, commune, distance, self.env, en["max_resultats"], self.post, self.get)
        except SourceError as exc:
            return self.page_entreprises(nonce, erreur=str(exc), saisie=saisie, status=400)
        except Exception as exc:  # jamais de détail technique dans la page
            log.exception("recherche La Bonne Boîte")
            return self.page_entreprises(nonce, erreur=f"Erreur inattendue ({type(exc).__name__}).", saisie=saisie, status=500)
        log.info("recherche entreprises : %s résultat(s)", len(resultats))
        return self.page_entreprises(nonce, resultats, saisie=saisie)

    def candidature_spontanee(self, formulaire):
        rome = (formulaire.get("rome") or "").strip().upper()
        siret = (formulaire.get("siret") or "").strip()
        nom = " ".join((formulaire.get("nom") or "").split())[:120]
        if not (bonne_boite.ROME_RE.match(rome) and re.fullmatch(r"\d{14}", siret) and nom):
            return Reponse(400, [("Content-Type", "text/plain")], b"requete invalide")
        entreprise = {"siret": siret, "nom": nom, "ville": " ".join((formulaire.get("ville") or "").split())[:80],
                      "secteur": " ".join((formulaire.get("secteur") or "").split())[:120],
                      "effectif": " ".join((formulaire.get("effectif") or "").split())[:40], "url": bonne_boite.ANNUAIRE + siret}
        metier = self.cfg.get("entreprises", {}).get("metiers", {}).get(rome, rome)
        offre = bonne_boite.offre_spontanee(entreprise, rome, metier)
        store = Store(self.db_path)
        try:
            existant = store.trouver(offre.source, offre.source_id)
            if existant:
                return self.redirige(f"/offre/{existant}?ok=deja")
            offre_id = store.add(offre, iso(utcnow()))
            store.set_statut(offre_id, "intéressante", note="Candidature spontanée (La Bonne Boîte)")
        finally:
            store.close()
        log.info("candidature spontanée -> offre %s", offre_id)
        return self.redirige(f"/offre/{offre_id}?ok=spont")

    def page_groupes(self, store, nonce, q):
        par = "societe" if q.get("par") == "societe" else "source"
        onglets = "".join(f'<a href="/groupes?par={c}"{" class=on" if par == c else ""}>{n}</a>'
                          for c, n in (("source", "Par source"), ("societe", "Par société")))
        cle = "source" if par == "source" else "societe"
        lignes = ""
        for g in store.groupes(par):
            score = badge_score(g["meilleur"])
            lien = f'/offres?{cle}={quote(g["nom"] or "")}'
            lignes += (f'<tr><td><a href="{lien}">{e(g["nom"] or "(vide)")}</a></td><td>{g["total"]}</td>'
                       f'<td>{g["nouvelles"] or 0}</td><td>{score}</td></tr>')
        corps = (f"<nav>{onglets}</nav><p class=\"mut\">Offres non écartées. Clique sur un nom pour voir ses offres.</p>"
                 f"<table><tr><th>{'Source' if par == 'source' else 'Société'}</th><th>Offres</th><th>Nouvelles</th>"
                 f"<th>Meilleur score</th></tr>{lignes}</table>")
        return self.page("Par source / société", corps, "groupes", nonce)

    def page_systeme(self, store, nonce):
        sources = store.sources_status()
        lignes = ""
        for nom, actif in self.cfg["sources"].items():
            s = sources.get(nom, {})
            ok = f'{quand(s["last_ok_at"])} ({s.get("last_count", 0)} offres)' if s.get("last_ok_at") else "—"
            err = f'<span class="err">{quand(s["last_error_at"])} {e(s["last_error"])}</span>' if s.get("last_error_at") else "—"
            lignes += f'<tr><td>{e(nom)}</td><td>{"oui" if actif else "non"}</td><td>{ok}</td><td>{err}</td></tr>'
        runs = "".join(
            f'<tr><td>{quand(r["started_at"])}</td><td class="{"ok" if r["ok"] else "err"}">{"ok" if r["ok"] else "échec"}</td>'
            f'<td>{r["found"]}</td><td>{r["new"]}</td><td>{r["scored"]}</td></tr>' for r in store.dernieres_executions(10))
        compte = " · ".join(f"{e(s)} : {n}" for s, n in sorted(store.compte_par_statut().items())) or "aucune offre"
        modele = self.cfg["scoring"]["modele"] or "non réglé"
        etat = self.ping(self.cfg["scoring"]["ollama_url"])
        corps = (f'<h2>Sources</h2><table><tr><th>Source</th><th>Activée</th><th>Dernier succès</th><th>Dernière erreur</th></tr>{lignes}</table>'
                 f'<h2>Dernières exécutions</h2><table><tr><th>Début</th><th>Résultat</th><th>Trouvées</th><th>Nouvelles</th><th>Scorées</th></tr>{runs}</table>'
                 f'<h2>Modèle</h2><p>{e(modele)} — <span class="{"ok" if etat else "err"}">{"joignable" if etat else "injoignable (éteint la nuit ?)"}</span></p>'
                 f"<h2>Offres par statut</h2><p>{compte}</p>")
        return self.page("Système", corps, "systeme", nonce)

    def page_login(self, message="", status=200):
        corps = ('<form class="f" method="post" action="/login"><input type="password" name="mot_de_passe" '
                 'autocomplete="current-password" autofocus required placeholder="Mot de passe"><button class="p">Entrer</button></form>')
        if message:
            corps += f'<p class="err">{e(message)}</p>'
        if not self.mdp_hash:
            corps += "<p class=err>Aucun mot de passe défini : lancer « python -m jobagent web-password ».</p>"
        return self.page("Connexion", corps, "", None, status)

    # --- routage ---------------------------------------------------------
    def en_tetes_session(self, valeur, https, duree):
        flags = "HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if https else "")
        return [("Set-Cookie", f"{COOKIE}={valeur}; Max-Age={duree}; {flags}")]

    def dispatch(self, methode, chemin, requete, formulaire, cookies, ip, https=False):
        maintenant = self.now()
        if chemin == "/healthz":
            return Reponse(200, [("Content-Type", "text/plain")], b"ok")
        nonce = self.sessions.verify(cookies.get(COOKIE), maintenant)

        if chemin == "/login":
            if methode == "POST":
                if self.limiteur.bloque(ip, maintenant):
                    return self.page_login("Trop d'essais : réessayer dans quelques minutes.", 429)
                if self.mdp_hash and auth.verify_password(formulaire.get("mot_de_passe", ""), self.mdp_hash):
                    self.limiteur.reussite(ip)
                    cookie = self.sessions.create(maintenant)
                    return self.redirige("/", self.en_tetes_session(cookie, https, self.sessions.duree))
                self.limiteur.echec(ip, maintenant)
                log.warning("connexion refusée (essai %s)", len(self.limiteur.echecs.get(ip, [])))
                return self.page_login("Mot de passe incorrect.", 401)
            return self.page_login()

        if not nonce:
            return self.redirige("/login")

        if methode == "POST":
            if not self.sessions.csrf_ok(nonce, formulaire.get("csrf")):
                return self.page("Requête refusée", "<p class=err>Jeton de sécurité invalide : recharger la page.</p>", "", nonce, 403)
            if chemin == "/logout":
                return self.redirige("/login", self.en_tetes_session("", https, 0))
            if chemin == "/entreprises":
                return self.recherche_entreprises(formulaire, nonce)
            if chemin == "/entreprises/spontanee":
                return self.candidature_spontanee(formulaire)
            if chemin.startswith("/offre/") and chemin.endswith("/statut"):
                return self.change_statut(chemin, formulaire)
            if chemin.startswith("/offre/") and chemin.endswith(("/preparer", "/brouillon")):
                return self.action_brouillon(chemin, formulaire, nonce)
            return Reponse(404, [("Content-Type", "text/plain")], b"introuvable")

        if methode != "GET":
            return Reponse(405, [("Content-Type", "text/plain")], b"methode non permise")
        store = Store(self.db_path)
        try:
            if chemin == "/":
                return self.page_traiter(store, nonce)
            if chemin == "/offres":
                return self.page_offres(store, nonce, requete)
            if chemin == "/candidatures":
                return self.page_candidatures(store, nonce)
            if chemin == "/entreprises":
                return self.page_entreprises(nonce)
            if chemin == "/groupes":
                return self.page_groupes(store, nonce, requete)
            if chemin == "/systeme":
                return self.page_systeme(store, nonce)
            if chemin.startswith("/offre/"):
                parties = chemin.split("/")
                if len(parties) == 4 and parties[2].isdigit() and parties[3] == "brouillon.txt":
                    return self.export_brouillon(store, int(parties[2]), requete.get("v"))
                if len(parties) == 3 and parties[2].isdigit():
                    version = int(requete["v"]) if requete.get("v", "").isdigit() else None
                    message = {"1": "Statut mis à jour.", "prep": "Préparation lancée.", "ver": "Nouvelle version enregistrée.",
                               "spont": "Entreprise ajoutée à ta liste : prépare la candidature spontanée ci-dessous.",
                               "deja": "Cette entreprise est déjà dans ta liste."}.get(
                        requete.get("ok", ""), "")
                    return self.page_offre(store, nonce, int(parties[2]), message, version)
            return self.page("Page introuvable", '<p><a href="/">Retour</a></p>', "", nonce, 404)
        finally:
            store.close()

    def action_brouillon(self, chemin, formulaire, nonce):
        parties = chemin.split("/")
        if len(parties) != 4 or not parties[2].isdigit():
            return Reponse(400, [("Content-Type", "text/plain")], b"requete invalide")
        offre_id, action = int(parties[2]), parties[3]
        store = Store(self.db_path)
        try:
            offre = store.get(offre_id)
            if not offre:
                return Reponse(404, [("Content-Type", "text/plain")], b"offre introuvable")
            if action == "preparer":
                refus = self.lancer_preparation(offre_id)
                if refus:
                    return self.page("Préparation impossible", f'<p class="err">{e(refus)}</p><p><a href="/offre/{offre_id}">Retour</a></p>',
                                     "", nonce, 409)
                return self.redirige(f"/offre/{offre_id}?ok=prep")
            champs = {k: formulaire.get(k, "")[:n].replace("\r\n", "\n") for k, n in LIMITES.items()}
            cv = self.lire_cv()
            champs["avertissements"] = "\n".join(
                f"{nom} : {p}" for nom, texte in (("lettre", champs["lettre"]), ("mail", champs["mail"]),
                                                  ("points_cv", champs["points_cv"].splitlines()),
                                                  ("questions", champs["questions"].splitlines()))
                for p in redaction.controler(nom, texte, offre, cv) if texte)
            champs.update(modele="modifié à la main", prompt_version=redaction.REDACTION_VERSION)
            store.add_brouillon(offre_id, champs, edite=True)
        finally:
            store.close()
        log.info("offre %s : nouvelle version du brouillon", offre_id)
        return self.redirige(f"/offre/{offre_id}?ok=ver")

    def export_brouillon(self, store, offre_id, version):
        o = store.get(offre_id)
        b = store.brouillon(offre_id, int(version) if (version or "").isdigit() else None) if o else None
        if not b:
            return Reponse(404, [("Content-Type", "text/plain")], b"brouillon introuvable")
        nom = f"candidature-{offre_id}-v{b['version']}.txt"
        return Reponse(200, [("Content-Type", "text/plain; charset=utf-8"),
                             ("Content-Disposition", f'attachment; filename="{nom}"')], self.texte_brouillon(o, b).encode("utf-8"))

    def change_statut(self, chemin, formulaire):
        parties = chemin.split("/")
        statut = formulaire.get("statut", "")
        if len(parties) != 4 or not parties[2].isdigit() or statut not in STATUTS:
            return Reponse(400, [("Content-Type", "text/plain")], b"requete invalide")
        store = Store(self.db_path)
        try:
            trouve = store.set_statut(int(parties[2]), statut, note=formulaire.get("note", ""))
        finally:
            store.close()
        if not trouve:
            return Reponse(404, [("Content-Type", "text/plain")], b"offre introuvable")
        log.info("offre %s -> %s", parties[2], statut)
        return self.redirige(f"/offre/{parties[2]}?ok=1")


def en_tetes_securite(https):
    base = [("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store")]
    return base + ([("Strict-Transport-Security", "max-age=31536000")] if https else [])


def faire_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "jobagent"
        sys_version = ""

        def _traiter(self, methode):
            parts = urlsplit(self.path)
            requete = {k: v[0] for k, v in parse_qs(parts.query).items()}
            formulaire = {}
            if methode == "POST":
                try:
                    taille = int(self.headers.get("Content-Length", 0))
                except ValueError:
                    taille = -1
                if not 0 <= taille <= CORPS_MAX:
                    self.send_error(413)
                    return
                formulaire = {k: v[0] for k, v in parse_qs(self.rfile.read(taille).decode("utf-8", "replace")).items()}
            cookies = {}
            for morceau in self.headers.get("Cookie", "").split(";"):
                if "=" in morceau:
                    cle, _, valeur = morceau.strip().partition("=")
                    cookies[cle] = valeur
            https = self.headers.get("X-Forwarded-Proto", "") == "https"
            ip = (self.headers.get("X-Real-IP") or self.client_address[0]).strip()[:45]
            rep = app.dispatch(methode, parts.path, requete, formulaire, cookies, ip, https)
            self.send_response(rep.status)
            for cle, valeur in [*rep.headers, *en_tetes_securite(https)]:
                self.send_header(cle, valeur)
            self.send_header("Content-Length", str(len(rep.body)))
            self.end_headers()
            self.wfile.write(rep.body)

        def do_GET(self):
            self._traiter("GET")

        def do_POST(self):
            self._traiter("POST")

        def log_message(self, fmt, *args):  # ni chemin complet, ni cookie, ni requête dans les journaux
            log.info("%s %s", self.command, urlsplit(self.path).path)

    return Handler


def serve(app, hote, port):
    ThreadingHTTPServer((hote, port), faire_handler(app)).serve_forever()
