"""Brouillons de candidature : contrôles anti-invention, génération avec faux modèle, préparation automatique."""
import json
from datetime import datetime, timezone

import pytest

from jobagent import redaction
from jobagent.errors import ScoreError
from jobagent.models import Offer
from jobagent.store import Store

CV = "Jean Martin\nTechnicien support, 5 ans chez Alpha Réseaux. Windows, Active Directory, GLPI. Lens (62)."
OFFRE = {"title": "Technicien Support", "company": "Acme", "location": "Lens", "contract": "CDI",
         "description": "Support N2, 35 heures, poste à pourvoir.", "salary_text": None}
LETTRE = ("Madame, Monsieur, je vous écris pour le poste de Technicien Support chez Acme. " +
          "Mon expérience de cinq ans chez Alpha Réseaux m'a appris à dépanner des postes Windows, gérer Active Directory et suivre les tickets dans GLPI. " * 6 +
          "Je serais heureux de vous rencontrer. Cordialement, Jean Martin")
MAIL = "Bonjour, vous trouverez ci-joint ma candidature au poste de Technicien Support, avec ma lettre et mon CV. Cordialement, Jean Martin"
CFG = {"ollama_url": "http://o.test", "modele": "m"}


def faux_modele(reponses):
    """Retourne un faux `chat` qui sert les réponses dans l'ordre (la dernière est répétée)."""
    appels = []

    def chat(url, modele, prompt):
        appels.append(prompt)
        i = min(len(appels) - 1, len(reponses) - 1)
        return reponses[i] if isinstance(reponses[i], str) else json.dumps(reponses[i], ensure_ascii=False)
    chat.appels = appels
    return chat


def modele_complet():
    def chat(url, modele, prompt):
        if "lettre de motivation" in prompt:
            return json.dumps({"lettre": LETTRE})
        if "courriel d'accompagnement" in prompt:
            return json.dumps({"mail": MAIL})
        if "mettre en avant" in prompt:
            return json.dumps({"points_cv": ["Active Directory : demandé par l'offre", "GLPI : suivi des tickets", "Windows : postes"]})
        return json.dumps({"questions": ["Parlez-moi de GLPI — piste : suivi de tickets chez Alpha Réseaux", "Comment gérez-vous un incident urgent ?", "Que savez-vous de notre secteur ?", "Quelles sont vos disponibilités ?", "Quelles sont vos prétentions ?"]})
    return chat


# --- contrôles -----------------------------------------------------------
def test_chiffre_invente_signale():
    assert redaction.controler("mail", "Je compte 12 ans d'expérience. " * 5, OFFRE, CV)
    assert not [p for p in redaction.controler("mail", "Cinq ans chez Alpha. " * 6, OFFRE, CV) if "chiffre" in p]
    assert not [p for p in redaction.controler("mail", "5 ans chez Alpha et 35 heures. " * 5, OFFRE, CV) if "chiffre" in p]


def test_email_telephone_formule_a_completer():
    assert any("e-mail" in p for p in redaction.controler("mail", "Écrivez à x@y.fr " + "mot " * 25, OFFRE, CV))
    assert any("téléphone" in p for p in redaction.controler("mail", "Appelez le 06 12 34 56 78 " + "mot " * 25, OFFRE, CV))
    assert any("compléter" in p for p in redaction.controler("mail", "Bonjour [Nom du recruteur] " + "mot " * 25, OFFRE, CV))
    assert any("compléter" in p for p in redaction.controler("mail", "<b>gras</b> " + "mot " * 25, OFFRE, CV))


def test_lettre_longueur_et_entreprise():
    assert any("longueur" in p for p in redaction.controler("lettre", "trop court Acme", OFFRE, CV))
    assert any("entreprise" in p for p in redaction.controler("lettre", "mot " * 200, OFFRE, CV))
    assert redaction.controler("lettre", LETTRE, OFFRE, CV) == []


def test_listes_et_entreprise_inconnue():
    assert any("élément" in p for p in redaction.controler("points_cv", ["un", "deux"], OFFRE, CV))
    inconnue = dict(OFFRE, company="Entreprise inconnue")
    assert not [p for p in redaction.controler("lettre", LETTRE.replace("Acme", ""), inconnue, CV) if "entreprise" in p]


# --- génération ----------------------------------------------------------
def test_rediger_brouillon_complet():
    b = redaction.rediger(OFFRE, CV, CFG, modele_complet())
    assert b["lettre"] == LETTRE and b["mail"] == MAIL and b["avertissements"] == ""
    assert b["objet"] == "Candidature : Technicien Support"
    assert b["points_cv"].count("\n") == 2 and b["questions"].count("\n") == 4


def test_nouvel_essai_avec_la_liste_des_defauts():
    mauvais = {"lettre": "Je compte 12 ans chez Acme. " * 30}
    chat = faux_modele([mauvais, {"lettre": LETTRE}])
    valeur, av = redaction._generer("lettre", "PROMPT", lambda d: d["lettre"], OFFRE, CV, chat, CFG)
    assert valeur == LETTRE and av == []
    assert "défauts" in chat.appels[1] and "12" in chat.appels[1]


def test_defauts_persistants_gardes_comme_avertissements():
    mauvais = {"lettre": "Je compte 12 ans chez Acme. " * 30}
    valeur, av = redaction._generer("lettre", "P", lambda d: d["lettre"], OFFRE, CV, faux_modele([mauvais]), CFG)
    assert valeur and any("chiffre" in a for a in av) and all(a.startswith("lettre :") for a in av)


def test_json_invalide_deux_fois():
    valeur, av = redaction._generer("lettre", "P", lambda d: d["lettre"], OFFRE, CV, faux_modele(["pas du json"]), CFG)
    assert valeur is None and av


def test_sans_modele_ou_sans_cv(tmp_path):
    with pytest.raises(ScoreError):
        redaction.rediger(OFFRE, CV, {"ollama_url": "x", "modele": ""})
    st = Store(":memory:")
    i = st.add(Offer(source="a", source_id="1", url="https://x.test/1", title="T", company="C"), "2026-12-14T00:00:00Z")
    with pytest.raises(ScoreError):
        redaction.preparer(st, i, "  ", CFG)
    with pytest.raises(ScoreError):
        redaction.preparer(st, 999, CV, CFG)


def test_objets_dans_les_listes_du_modele():
    assert redaction._liste([{"question": "Q ?", "piste": "R"}, "- simple", "", None]) == ["Q ? — R", "simple", "None"]


# --- stockage et préparation automatique ----------------------------------
def base_avec_offres():
    st = Store(":memory:")
    ids = []
    for n, score in enumerate((90, 80, 75, 60, 85)):
        i = st.add(Offer(source="a", source_id=str(n), url=f"https://x.test/{n}", title="Technicien Support", company="Acme",
                         location="Lens", description="Support N2, 35 heures."), "2026-12-14T08:00:00Z")
        st.set_score(i, {"score": score, "pourquoi": "ok"}, "h")
        ids.append(i)
    return st, ids


def test_versions_du_brouillon():
    st, ids = base_avec_offres()
    assert st.add_brouillon(ids[0], {"lettre": "v1"}) == 1
    assert st.add_brouillon(ids[0], {"lettre": "v2"}, edite=True) == 2
    assert st.brouillon(ids[0])["lettre"] == "v2" and st.brouillon(ids[0], 1)["lettre"] == "v1"
    assert [v["version"] for v in st.versions_brouillon(ids[0])] == [2, 1]
    assert st.brouillon(ids[1]) is None


def test_preparation_auto_respecte_seuil_limite_et_doublons():
    st, ids = base_avec_offres()
    cfg = {"scoring": CFG, "preparation": {"automatique": True, "seuil": 70, "max_par_jour": 2}}
    maintenant = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    assert redaction.preparer_auto(st, CV, cfg, modele_complet(), maintenant) == 2
    assert st.avec_brouillon() == {ids[0], ids[4]}          # les deux meilleurs scores (90 et 85)
    assert redaction.preparer_auto(st, CV, cfg, modele_complet(), maintenant) == 0   # limite du jour atteinte
    cfg["preparation"]["max_par_jour"] = 10
    assert redaction.preparer_auto(st, CV, cfg, modele_complet(), maintenant) == 2   # 80 et 75, jamais le 60 (< seuil)
    assert ids[3] not in st.avec_brouillon()


def test_preparation_auto_desactivee_ou_sans_modele():
    st, _ = base_avec_offres()
    cfg = {"scoring": CFG, "preparation": {"automatique": False, "seuil": 0, "max_par_jour": 5}}
    assert redaction.preparer_auto(st, CV, cfg, modele_complet()) == 0
    cfg = {"scoring": {"modele": ""}, "preparation": {"automatique": True, "seuil": 0, "max_par_jour": 5}}
    assert redaction.preparer_auto(st, CV, cfg, modele_complet()) == 0


def test_preparation_auto_s_arrete_si_le_modele_est_injoignable():
    st, _ = base_avec_offres()
    cfg = {"scoring": CFG, "preparation": {"automatique": True, "seuil": 0, "max_par_jour": 5}}
    appels = []

    def panne(url, modele, prompt):
        appels.append(1)
        raise ScoreError("Ollama injoignable")
    msgs = []
    assert redaction.preparer_auto(st, CV, cfg, panne, log=msgs.append) == 0
    assert len(msgs) == 2          # deux échecs, puis arrêt (pas cinq)


def test_prompts_candidature_spontanee():
    from jobagent import redaction as r
    offre = {"source": "labonneboite", "title": "Candidature spontanée — Maintenance", "company": "ACME", "location": "Lens",
             "contract": "inconnu", "description": "Candidature spontanée : aucune annonce n'est publiée."}
    assert "SPONTANÉE" in r.prompt_lettre("cv", offre) and "SPONTANÉE" in r.prompt_mail("cv", offre)
    assert "aucune annonce" in r.prompt_lettre("cv", offre)
    classique = dict(offre, source="adzuna")
    assert "SPONTANÉE" not in r.prompt_lettre("cv", classique)
    res = r.rediger(offre, "CV Dupont", {"modele": "m", "ollama_url": "u"}, chat=lambda *a: '{"lettre": "x"}')
    assert res["objet"] == "Candidature spontanée — Maintenance"      # pas de « Candidature : Candidature spontanée »
