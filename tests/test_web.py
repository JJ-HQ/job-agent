"""Page web : authentification, pages, statuts, sécurité. Aucun accès réseau."""
import re

import pytest

from jobagent import auth, web
from jobagent.models import Offer
from jobagent.store import Store

MDP = "un-mot-de-passe-long"
SECRET = b"s" * 32


@pytest.fixture
def ctx(tmp_path):
    db = tmp_path / "jobs.db"
    store = Store(db)
    ids = {}
    for nom, score, statut in (("Technicien Support", 82, "nouvelle"), ("Technicien Réseau", 55, "nouvelle"),
                               ("Poste faible", 20, "nouvelle"), ("Sans score", None, "nouvelle"), ("Ecartée", 90, "écartée")):
        i = store.add(Offer(source="adzuna", source_id=nom, url=f"https://ex.test/{nom.replace(' ', '')}", title=nom,
                            company="Acme", location="Lens", description="<script>alert(1)</script> Texte"), "2026-12-14T08:00:00Z")
        if score is not None:
            store.set_score(i, {"score": score, "pourquoi": "Bon <b>profil</b>", "points_forts": ["réseau"], "manques": ["x"]}, "h")
        store.set_statut(i, statut)
        ids[nom] = i
    store.close()
    cfg = {"resume": {"score_minimum": 50}, "sources": {"adzuna": True, "france_travail": True},
           "scoring": {"modele": "test", "ollama_url": "http://o.test"}, "web": {"session_heures": 12}}
    app = web.App(cfg, {"WEB_PASSWORD_HASH": auth.hash_password(MDP)}, db, SECRET, now=lambda: 1_000_000.0, ping=lambda u: True)
    return app, ids


def connexion(app):
    rep = app.dispatch("POST", "/login", {}, {"mot_de_passe": MDP}, {}, "1.2.3.4")
    assert rep.status == 303
    cookie = dict(rep.headers)["Set-Cookie"].split(";")[0].split("=", 1)[1]
    return {web.COOKIE: cookie}


def texte(rep):
    return rep.body.decode("utf-8")


def csrf_de(app, cookies):
    return app.sessions.csrf(app.sessions.verify(cookies[web.COOKIE], 1_000_000.0))


def test_mot_de_passe_hache_et_verifie():
    h = auth.hash_password(MDP)
    assert MDP not in h and auth.verify_password(MDP, h)
    assert not auth.verify_password("autre-mot-de-passe", h)
    assert not auth.verify_password(MDP, "") and not auth.verify_password(MDP, "n'importe quoi")
    with pytest.raises(ValueError):
        auth.hash_password("court")


def test_pages_exigent_la_connexion(ctx):
    app, _ = ctx
    for chemin in ("/", "/offres", "/systeme", "/offre/1"):
        rep = app.dispatch("GET", chemin, {}, {}, {}, "1.2.3.4")
        assert rep.status == 303 and dict(rep.headers)["Location"] == "/login"
    assert app.dispatch("GET", "/healthz", {}, {}, {}, "1.2.3.4").status == 200


def test_mauvais_mot_de_passe_puis_blocage(ctx):
    app, _ = ctx
    for _ in range(5):
        assert app.dispatch("POST", "/login", {}, {"mot_de_passe": "faux"}, {}, "9.9.9.9").status == 401
    # même le bon mot de passe est refusé pendant le blocage
    assert app.dispatch("POST", "/login", {}, {"mot_de_passe": MDP}, {}, "9.9.9.9").status == 429
    # une autre adresse n'est pas touchée
    assert app.dispatch("POST", "/login", {}, {"mot_de_passe": MDP}, {}, "8.8.8.8").status == 303


def test_sans_mot_de_passe_defini_aucune_connexion(ctx):
    app, _ = ctx
    app.mdp_hash = ""
    assert app.dispatch("POST", "/login", {}, {"mot_de_passe": ""}, {}, "1.1.1.1").status == 401


def test_cookie_securise(ctx):
    app, _ = ctx
    rep = app.dispatch("POST", "/login", {}, {"mot_de_passe": MDP}, {}, "1.2.3.4", https=True)
    cookie = dict(rep.headers)["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Secure" in cookie


def test_session_expiree_ou_falsifiee(ctx):
    app, _ = ctx
    cookies = connexion(app)
    app.now = lambda: 1_000_000.0 + 13 * 3600
    assert app.dispatch("GET", "/", {}, {}, cookies, "1.2.3.4").status == 303
    app.now = lambda: 1_000_000.0
    faux = {web.COOKIE: cookies[web.COOKIE][:-3] + "abc"}
    assert app.dispatch("GET", "/", {}, {}, faux, "1.2.3.4").status == 303


def test_a_traiter_filtre_par_seuil_et_statut(ctx):
    app, _ = ctx
    page = texte(app.dispatch("GET", "/", {}, {}, connexion(app), "1.2.3.4"))
    assert "Technicien Support" in page and "Technicien Réseau" in page
    assert "Poste faible" not in page and "Ecartée" not in page
    assert "Sans score" in page


def test_filtres_de_la_liste(ctx):
    app, _ = ctx
    c = connexion(app)
    page = texte(app.dispatch("GET", "/offres", {"min": "60"}, {}, c, "1.2.3.4"))
    assert "Technicien Support" in page and "Technicien Réseau" not in page
    page = texte(app.dispatch("GET", "/offres", {"statut": "écartée"}, {}, c, "1.2.3.4"))
    assert "Ecartée" in page and "Technicien Support" not in page
    # une recherche avec des caractères spéciaux SQL ne casse rien
    for q in ("%", "_", "'; DROP TABLE offers;--", "\\"):
        assert app.dispatch("GET", "/offres", {"q": q, "min": "abc", "page": "zzz"}, {}, c, "1.2.3.4").status == 200
    assert "Technicien Support" in texte(app.dispatch("GET", "/offres", {"q": "support"}, {}, c, "1.2.3.4"))


def test_fiche_echappe_le_contenu(ctx):
    app, ids = ctx
    page = texte(app.dispatch("GET", f"/offre/{ids['Technicien Support']}", {}, {}, connexion(app), "1.2.3.4"))
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "<b>profil</b>" not in page and "&lt;b&gt;profil" in page
    assert "réseau" in page and "Ouvrir l'offre d'origine" in page


def test_lien_non_http_non_cliquable():
    assert web.lien_sur("javascript:alert(1)") is None and web.lien_sur("data:text/html,x") is None
    assert web.lien_sur("https://ex.test/a") == "https://ex.test/a"


def test_changement_de_statut_exige_csrf(ctx):
    app, ids = ctx
    c, i = connexion(app), ids["Technicien Support"]
    assert app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "postulée"}, c, "1.2.3.4").status == 403
    assert app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "postulée", "csrf": "faux"}, c, "1.2.3.4").status == 403
    rep = app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "postulée", "csrf": csrf_de(app, c)}, c, "1.2.3.4")
    assert rep.status == 303
    assert Store(app.db_path).get(i)["statut"] == "postulée"
    assert "Statut mis à jour" in texte(app.dispatch("GET", f"/offre/{i}", {"ok": "1"}, {}, c, "1.2.3.4"))


def test_statut_invalide_ou_offre_inconnue(ctx):
    app, ids = ctx
    c = connexion(app)
    jeton = csrf_de(app, c)
    assert app.dispatch("POST", f"/offre/{ids['Poste faible']}/statut", {}, {"statut": "n'importe", "csrf": jeton}, c, "1.2.3.4").status == 400
    assert app.dispatch("POST", "/offre/9999/statut", {}, {"statut": "vue", "csrf": jeton}, c, "1.2.3.4").status == 404
    assert app.dispatch("GET", "/offre/abc", {}, {}, c, "1.2.3.4").status == 404
    assert app.dispatch("GET", "/offre/9999", {}, {}, c, "1.2.3.4").status == 404


def test_deconnexion(ctx):
    app, _ = ctx
    c = connexion(app)
    rep = app.dispatch("POST", "/logout", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4")
    assert rep.status == 303 and "Max-Age=0" in dict(rep.headers)["Set-Cookie"]


def test_systeme_sans_fuite_de_secret(ctx):
    app, _ = ctx
    app.env["FRANCE_TRAVAIL_CLIENT_SECRET"] = "SECRET-A-NE-JAMAIS-VOIR"
    page = texte(app.dispatch("GET", "/systeme", {}, {}, connexion(app), "1.2.3.4"))
    assert "SECRET-A-NE-JAMAIS-VOIR" not in page and "scrypt$" not in page
    assert "adzuna" in page and "joignable" in page


def test_systeme_ollama_injoignable(ctx):
    app, _ = ctx
    app.ping = lambda u: False
    assert "injoignable" in texte(app.dispatch("GET", "/systeme", {}, {}, connexion(app), "1.2.3.4"))


def test_methode_non_permise(ctx):
    app, _ = ctx
    assert app.dispatch("DELETE", "/offres", {}, {}, connexion(app), "1.2.3.4").status == 405


def test_en_tetes_de_securite():
    noms = dict(web.en_tetes_securite(True))
    assert "frame-ancestors 'none'" in noms["Content-Security-Policy"] and noms["X-Frame-Options"] == "DENY"
    assert "Strict-Transport-Security" in noms and "Strict-Transport-Security" not in dict(web.en_tetes_securite(False))


def test_limiteur_expire():
    lim = auth.Limiteur(max_echecs=2, fenetre_s=60)
    lim.echec("a", 0); lim.echec("a", 1)
    assert lim.bloque("a", 2) and not lim.bloque("a", 100)


def test_ecriture_du_hash_dans_env(tmp_path):
    from jobagent.config import load_env, set_env_value
    p = tmp_path / ".env"
    p.write_text("A=1\nWEB_PASSWORD_HASH=ancien\nB=2\n")
    h = auth.hash_password(MDP)
    set_env_value(p, "WEB_PASSWORD_HASH", h)
    env = load_env(p)
    assert env == {"A": "1", "B": "2", "WEB_PASSWORD_HASH": h}
    assert oct(p.stat().st_mode)[-3:] == "600" and auth.verify_password(MDP, env["WEB_PASSWORD_HASH"])


def test_secret_de_session_cree_une_fois(tmp_path):
    k1 = auth.load_secret(tmp_path / "web_secret")
    assert len(k1) == 32 and auth.load_secret(tmp_path / "web_secret") == k1
    assert oct((tmp_path / "web_secret").stat().st_mode)[-3:] == "600"


def test_vue_par_source_et_par_societe(ctx):
    app, _ = ctx
    c = connexion(app)
    page = texte(app.dispatch("GET", "/groupes", {}, {}, c, "1.2.3.4"))
    assert "adzuna" in page and "Par source" in page
    page = texte(app.dispatch("GET", "/groupes", {"par": "societe"}, {}, c, "1.2.3.4"))
    assert "Acme" in page and "/offres?societe=Acme" in page
    # l'offre écartée n'est pas comptée : 4 offres restent
    assert re.search(r"<td>4</td>", page)
    # un nom piégé ne casse ni le HTML ni la requête
    assert app.dispatch("GET", "/groupes", {"par": "x'; DROP TABLE offers;--"}, {}, c, "1.2.3.4").status == 200


def test_filtre_par_societe(ctx):
    app, _ = ctx
    c = connexion(app)
    page = texte(app.dispatch("GET", "/offres", {"societe": "Acme"}, {}, c, "1.2.3.4"))
    assert "Technicien Support" in page and "retirer le filtre" in page
    page = texte(app.dispatch("GET", "/offres", {"societe": "Inconnue SA"}, {}, c, "1.2.3.4"))
    assert "Technicien Support" not in page and "0 offre(s)" in page


def test_postuler_enregistre_date_note_et_historique(ctx):
    app, ids = ctx
    c, i = connexion(app), ids["Technicien Support"]
    jeton = csrf_de(app, c)
    rep = app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "postulée", "csrf": jeton,
                       "note": "par e-mail à <b>M. Dupont</b>"}, c, "1.2.3.4")
    assert rep.status == 303
    st = Store(app.db_path)
    o = st.get(i)
    assert o["statut"] == "postulée" and o["statut_le"]
    assert st.historique(i)[0]["note"] == "par e-mail à <b>M. Dupont</b>"
    fiche = texte(app.dispatch("GET", f"/offre/{i}", {}, {}, c, "1.2.3.4"))
    assert "Historique" in fiche and "&lt;b&gt;M. Dupont" in fiche and "<b>M. Dupont</b>" not in fiche
    page = texte(app.dispatch("GET", "/candidatures", {}, {}, c, "1.2.3.4"))
    assert "Technicien Support" in page and "&lt;b&gt;M. Dupont" in page and "Technicien Réseau" not in page
    # la réponse reçue garde la date de candidature et ajoute une ligne d'historique
    app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "réponse", "csrf": jeton, "note": "entretien le 20/12"}, c, "1.2.3.4")
    page = texte(app.dispatch("GET", "/candidatures", {}, {}, c, "1.2.3.4"))
    assert "entretien le 20/12" in page and "par e-mail" in page
    assert [h["statut"] for h in st.historique(i)][:2] == ["réponse", "postulée"]
    # l'offre postulée n'est plus dans « À traiter »
    assert "Technicien Support" not in texte(app.dispatch("GET", "/", {}, {}, c, "1.2.3.4"))


def test_candidatures_vide(ctx):
    app, _ = ctx
    assert "Aucune candidature" in texte(app.dispatch("GET", "/candidatures", {}, {}, connexion(app), "1.2.3.4"))


def test_note_trop_longue_tronquee(ctx):
    app, ids = ctx
    c, i = connexion(app), ids["Poste faible"]
    app.dispatch("POST", f"/offre/{i}/statut", {}, {"statut": "vue", "csrf": csrf_de(app, c), "note": "x" * 5000}, c, "1.2.3.4")
    assert len(Store(app.db_path).historique(i)[0]["note"]) == 300


def test_migration_d_une_ancienne_base(tmp_path):
    import sqlite3
    db = tmp_path / "vieille.db"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE offers (id INTEGER PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
        url TEXT NOT NULL, url_key TEXT NOT NULL, dedupe_key TEXT NOT NULL, title TEXT NOT NULL, company TEXT, location TEXT,
        remote TEXT, contract TEXT, salary_text TEXT, published_at TEXT, description TEXT, first_seen_at TEXT NOT NULL,
        score INTEGER, pourquoi TEXT, details_json TEXT, cv_hash TEXT, statut TEXT NOT NULL DEFAULT 'nouvelle', erreur TEXT,
        UNIQUE (source, source_id));
        INSERT INTO offers (source, source_id, url, url_key, dedupe_key, title, first_seen_at) VALUES ('a','1','u','u','d','T','2026-01-01T00:00:00Z');""")
    con.commit(); con.close()
    st = Store(db)
    assert st.set_statut(1, "postulée", note="ok") and st.get(1)["statut_le"]
    assert len(st.candidatures()) == 1
    assert Store(db).get(1)["statut"] == "postulée"   # réouverture sans erreur


# --- phase 2b : brouillons ------------------------------------------------
def app_avec_modele(ctx, tmp_path, chat):
    app, ids = ctx
    cv = tmp_path / "cv.txt"
    cv.write_text("Jean Martin. Technicien support, 5 ans chez Alpha. Windows, GLPI.", encoding="utf-8")
    app.cv_path, app.chat, app.lancer = cv, chat, (lambda travail: travail())
    return app, ids


def bon_modele(url, modele, prompt):
    import json
    texte = ("Je candidate au poste de Technicien Support chez Acme. Mon expérience de cinq ans chez Alpha sur Windows et GLPI "
             "correspond au besoin de support N2. ") * 5 + "Cordialement, Jean Martin"
    if "lettre de motivation" in prompt:
        return json.dumps({"lettre": texte})
    if "courriel" in prompt:
        return json.dumps({"mail": "Bonjour, ci-joint ma candidature pour le poste de Technicien Support, avec ma lettre et mon CV. Cordialement, Jean Martin"})
    if "mettre en avant" in prompt:
        return json.dumps({"points_cv": ["GLPI : tickets", "Windows : postes", "Alpha : cinq ans"]})
    return json.dumps({"questions": ["Parlez de GLPI", "Votre expérience ?", "Vos disponibilités ?"]})


def test_preparer_cree_un_brouillon_visible(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    c, i = connexion(app), ids["Technicien Support"]
    assert "Préparer la candidature" in texte(app.dispatch("GET", f"/offre/{i}", {}, {}, c, "1.2.3.4"))
    rep = app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4")
    assert rep.status == 303
    fiche = texte(app.dispatch("GET", f"/offre/{i}", {"ok": "prep"}, {}, c, "1.2.3.4"))
    assert "Lettre de motivation" in fiche and "Technicien Support chez Acme" in fiche and "relis chaque phrase" in fiche
    assert "Régénérer une version" in fiche and "brouillon.txt?v=1" in fiche


def test_preparer_exige_csrf_et_connexion(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    i = ids["Technicien Support"]
    assert app.dispatch("POST", f"/offre/{i}/preparer", {}, {}, {}, "1.2.3.4").status == 303   # redirigé vers /login
    c = connexion(app)
    assert app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": "faux"}, c, "1.2.3.4").status == 403
    assert Store(app.db_path).brouillon(i) is None


def test_une_seule_preparation_a_la_fois(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    app.lancer = lambda travail: None          # la tâche de fond ne se termine pas
    c = connexion(app)
    jeton = csrf_de(app, c)
    assert app.dispatch("POST", f"/offre/{ids['Technicien Support']}/preparer", {}, {"csrf": jeton}, c, "1.2.3.4").status == 303
    rep = app.dispatch("POST", f"/offre/{ids['Technicien Réseau']}/preparer", {}, {"csrf": jeton}, c, "1.2.3.4")
    assert rep.status == 409 and "déjà en cours" in texte(rep)
    assert "Préparation en cours" in texte(app.dispatch("GET", f"/offre/{ids['Technicien Support']}", {}, {}, c, "1.2.3.4"))


def test_echec_du_modele_affiche_sans_detail_technique(ctx, tmp_path):
    from jobagent.errors import ScoreError

    def panne(url, modele, prompt):
        raise ScoreError("Ollama injoignable : ConnectionError")
    app, ids = app_avec_modele(ctx, tmp_path, panne)
    c, i = connexion(app), ids["Technicien Support"]
    app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4")
    fiche = texte(app.dispatch("GET", f"/offre/{i}", {}, {}, c, "1.2.3.4"))
    assert "La dernière préparation a échoué" in fiche and not app.en_cours
    assert app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4").status == 303   # on peut réessayer


def test_modifier_cree_une_version_et_controle_les_ajouts(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    c, i = connexion(app), ids["Technicien Support"]
    jeton = csrf_de(app, c)
    app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": jeton}, c, "1.2.3.4")
    champs = {"csrf": jeton, "objet": "Candidature", "lettre": "Je compte 12 ans d'expérience <script>x</script> chez Acme.",
              "mail": "Bonjour", "points_cv": "GLPI", "questions": "Q ?"}
    assert app.dispatch("POST", f"/offre/{i}/brouillon", {}, champs, c, "1.2.3.4").status == 303
    st = Store(app.db_path)
    assert [v["version"] for v in st.versions_brouillon(i)] == [2, 1]
    assert st.brouillon(i, 1)["lettre"] != st.brouillon(i)["lettre"]            # l'ancienne version est conservée
    fiche = texte(app.dispatch("GET", f"/offre/{i}", {}, {}, c, "1.2.3.4"))
    assert "Points à vérifier" in fiche and "12" in fiche                     # le chiffre inventé est signalé
    assert "<script>x</script>" not in fiche and "&lt;script&gt;" in fiche      # et rien n'est interprété comme du HTML
    ancienne = texte(app.dispatch("GET", f"/offre/{i}", {"v": "1"}, {}, c, "1.2.3.4"))
    assert "Technicien Support chez Acme" in ancienne                         # on peut rouvrir la version 1


def test_champs_trop_longs_tronques(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    c, i = connexion(app), ids["Technicien Support"]
    app.dispatch("POST", f"/offre/{i}/brouillon", {}, {"csrf": csrf_de(app, c), "lettre": "x" * 20000, "objet": "o" * 999}, c, "1.2.3.4")
    b = Store(app.db_path).brouillon(i)
    assert len(b["lettre"]) == 4000 and len(b["objet"]) == 200


def test_export_texte(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    c, i = connexion(app), ids["Technicien Support"]
    assert app.dispatch("GET", f"/offre/{i}/brouillon.txt", {}, {}, c, "1.2.3.4").status == 404     # pas encore de brouillon
    app.dispatch("POST", f"/offre/{i}/preparer", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4")
    rep = app.dispatch("GET", f"/offre/{i}/brouillon.txt", {"v": "1"}, {}, c, "1.2.3.4")
    assert rep.status == 200 and "attachment" in dict(rep.headers)["Content-Disposition"]
    assert "--- LETTRE ---" in texte(rep) and "GLPI" in texte(rep)
    assert app.dispatch("GET", f"/offre/{i}/brouillon.txt", {}, {}, {}, "1.2.3.4").status == 303   # connexion exigée


def test_sans_modele_regle(ctx, tmp_path):
    app, ids = app_avec_modele(ctx, tmp_path, bon_modele)
    app.cfg["scoring"]["modele"] = ""
    c = connexion(app)
    rep = app.dispatch("POST", f"/offre/{ids['Technicien Support']}/preparer", {}, {"csrf": csrf_de(app, c)}, c, "1.2.3.4")
    assert rep.status == 409 and "Aucun modèle" in texte(rep)


# --- Entreprises qui recrutent (La Bonne Boîte) -------------------------------------------------
def ctx_entreprises(app, tmp_path, reponses=None):
    from tests.helpers import FakeResponse, fixture
    app.env.update(FRANCE_TRAVAIL_CLIENT_ID="ID-X", FRANCE_TRAVAIL_CLIENT_SECRET="SECRET-X")
    app.cfg.update(recherche={"lieux": ["Lens"], "communes_insee": {"Lens": "62498"}},
                   entreprises={"metiers": {"I1401": "Maintenance informatique"}, "distance_km": 30, "max_resultats": 25})
    appels = []
    app.post = lambda url, data, timeout: FakeResponse({"access_token": "T", "expires_in": 1500})
    app.get = lambda url, params, headers, timeout: (appels.append(params), FakeResponse(reponses or fixture("bonne_boite.json")))[1]
    return appels


def test_entreprises_exige_connexion_et_csrf(ctx, tmp_path):
    app, _ = ctx
    assert app.dispatch("GET", "/entreprises", {}, {}, {}, "1.2.3.4").status == 303
    assert app.dispatch("POST", "/entreprises", {}, {"rome": "I1401"}, {}, "1.2.3.4").status == 303
    c = connexion(app)
    assert app.dispatch("POST", "/entreprises", {}, {"csrf": "faux"}, c, "1.2.3.4").status == 403
    assert app.dispatch("POST", "/entreprises/spontanee", {}, {"csrf": "faux"}, c, "1.2.3.4").status == 403


def test_get_entreprises_n_appelle_pas_l_api(ctx, tmp_path):
    app, _ = ctx
    appels = ctx_entreprises(app, tmp_path)
    c = connexion(app)
    rep = app.dispatch("GET", "/entreprises", {}, {}, c, "1.2.3.4")
    assert rep.status == 200 and "Lens (62498)" in texte(rep) and "I1401 — Maintenance informatique" in texte(rep) and appels == []


def test_recherche_affiche_les_entreprises_triees(ctx, tmp_path):
    app, _ = ctx
    appels = ctx_entreprises(app, tmp_path)
    c = connexion(app)
    rep = app.dispatch("POST", "/entreprises", {}, {"csrf": csrf_de(app, c), "rome_liste": "I1401", "commune_liste": "62498", "distance": "30"}, c, "1.2.3.4")
    t = texte(rep)
    assert rep.status == 200 and len(appels) == 1 and appels[0]["rome"] == "I1401"
    assert t.index("GRANDE SOCIETE INFO") < t.index("PETITE ENTREPRISE") and "fort potentiel" in t
    assert "SECRET-X" not in t and "T</" not in t


def test_recherche_limitee_dans_le_temps(ctx, tmp_path):
    app, _ = ctx
    appels = ctx_entreprises(app, tmp_path)
    c = connexion(app)
    f = {"csrf": csrf_de(app, c), "rome_liste": "I1401", "commune_liste": "62498"}
    assert app.dispatch("POST", "/entreprises", {}, f, c, "1.2.3.4").status == 200
    assert app.dispatch("POST", "/entreprises", {}, f, c, "1.2.3.4").status == 429 and len(appels) == 1


def test_recherche_erreurs_sans_appel_ou_lisibles(ctx, tmp_path):
    app, _ = ctx
    appels = ctx_entreprises(app, tmp_path)
    c = connexion(app)
    rep = app.dispatch("POST", "/entreprises", {}, {"csrf": csrf_de(app, c), "rome": "zz", "commune": "62498"}, c, "1.2.3.4")
    assert rep.status == 400 and "code ROME invalide" in texte(rep) and appels == []


def test_candidature_spontanee_cree_une_offre_une_seule_fois(ctx, tmp_path):
    app, _ = ctx
    ctx_entreprises(app, tmp_path)
    c = connexion(app)
    f = {"csrf": csrf_de(app, c), "siret": "12345678901234", "nom": "GRANDE <b>SOCIETE</b>", "ville": "Lens", "secteur": "Info",
         "effectif": "50 à 99 salariés", "rome": "I1401"}
    rep = app.dispatch("POST", "/entreprises/spontanee", {}, f, c, "1.2.3.4")
    assert rep.status == 303
    lieu = dict(rep.headers)["Location"]
    assert lieu.endswith("?ok=spont")
    page = texte(app.dispatch("GET", lieu.split("?")[0], {"ok": "spont"}, {}, c, "1.2.3.4"))
    assert "Candidature spontanée — Maintenance informatique" in page and "&lt;b&gt;SOCIETE" in page and "<b>SOCIETE" not in page
    assert "Fiche de l'entreprise" in page and "intéressante" in page
    rep2 = app.dispatch("POST", "/entreprises/spontanee", {}, f, c, "1.2.3.4")
    assert dict(rep2.headers)["Location"] == lieu.replace("spont", "deja")


def test_candidature_spontanee_refuse_les_donnees_invalides(ctx, tmp_path):
    app, _ = ctx
    c = connexion(app)
    for f in ({"siret": "1", "nom": "X", "rome": "I1401"}, {"siret": "12345678901234", "nom": "", "rome": "I1401"},
              {"siret": "12345678901234", "nom": "X", "rome": "zz"}):
        assert app.dispatch("POST", "/entreprises/spontanee", {}, {**f, "csrf": csrf_de(app, c)}, c, "1.2.3.4").status == 400


def test_page_a_traiter_montre_les_relances(ctx):
    from datetime import datetime, timedelta, timezone
    app, ids = ctx
    s = Store(app.db_path)
    ancien = (datetime.now(timezone.utc) - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    s.set_statut(ids["Technicien Réseau"], "postulée", quand=ancien)
    s.close()
    c = connexion(app)
    t = texte(app.dispatch("GET", "/", {}, {}, c, "1.2.3.4"))
    assert "À relancer (1)" in t and "12 j" in t
