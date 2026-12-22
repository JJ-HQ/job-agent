import imaplib
from datetime import datetime, timedelta, timezone

import pytest

from jobagent.errors import SourceError
from jobagent.filtre import dedupe, prefilter
from jobagent.run import run
from jobagent.sources import mail_alertes as ma
from jobagent.store import Store
from tests.helpers import FIX, base_cfg

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
ENV = {"ALERTES_IMAP_USER": "alertes@exemple.test", "ALERTES_IMAP_PASSWORD": "MOT-DE-PASSE-SECRET"}
MJ = (FIX / "meteojob_alerte.eml").read_bytes()
IND = (FIX / "indeed_alerte.eml").read_bytes()
RECAP = (FIX / "indeed_recap.eml").read_bytes()


class FakeImap:
    """Imite imaplib.IMAP4_SSL : enregistre les commandes pour vérifier la lecture seule."""
    mails = []
    log = []
    fail_login = False

    def __init__(self, host, port, ssl_context=None, timeout=None):
        FakeImap.log = [("connect", host, port)]

    def authenticate(self, mech, cb):
        FakeImap.log.append(("authenticate", mech, cb(b"")))

    def login(self, user, pwd):
        if not (user + pwd).isascii():
            raise UnicodeEncodeError("ascii", user + pwd, 0, 1, "ordinal not in range(128)")
        if FakeImap.fail_login:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] " + pwd)
        FakeImap.log.append(("login",))

    def select(self, folder, readonly=False):
        FakeImap.log.append(("select", folder, readonly))
        return "OK", [b"1"]

    def search(self, charset, *crit):
        FakeImap.log.append(("search",) + crit)
        return "OK", [" ".join(str(i + 1) for i in range(len(FakeImap.mails))).encode()]

    def fetch(self, num, what):
        FakeImap.log.append(("fetch", num, what))
        raw = FakeImap.mails[int(num) - 1]
        if "HEADER.FIELDS" in what:
            head = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            return "OK", [(f"{num} (RFC822.SIZE {len(raw)} BODY[HEADER.FIELDS (FROM)] {{{len(head)}}}".encode(), head), b")"]
        return "OK", [(f"{num} (BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        FakeImap.log.append(("logout",))


def scan(*mails, cfg=None, now=NOW):
    FakeImap.mails, FakeImap.fail_login = list(mails), False
    cfg = cfg or base_cfg()
    return ma.fetch(cfg, ENV, now=now, imap_cls=FakeImap)


# ---------------------------------------------------------------- Meteojob

def test_meteojob_cinq_offres():
    offers, warnings = scan(MJ)
    assert warnings == [] and len(offers) == 5
    a, b = offers[0], offers[1]
    assert (a.title, a.company, a.location) == ("Technicien Informatique (h/f)", "ADECCO", "Roubaix")
    assert a.contract == "intérim" and a.salary_text == "30 000 € - 35 000 €"
    assert (b.company, b.location) == ("Manpower", "Lille") and "3 mois" in b.description
    assert offers[3].location == "Villeneuve-d'Ascq" and offers[2].salary_text is None
    assert offers[0].published_at == "2026-12-21T06:24:47Z"


def test_meteojob_lien_nettoye_sans_jeton_ni_suivi():
    offers, _ = scan(MJ)
    assert offers[0].url == "https://www.meteojob.com/jobs/58701107"
    assert all("auth" not in o.url and "utm" not in o.url and "?" not in o.url for o in offers)
    assert len({o.source_id for o in offers}) == 5 and offers[0].source == "meteojob_mail"


# ---------------------------------------------------------------- Indeed

def test_indeed_une_offre():
    offers, warnings = scan(IND)
    assert warnings == [] and len(offers) == 1
    o = offers[0]
    assert (o.title, o.company, o.location) == ("IT Manager (Infrastructure & Support)", "apsuper", "Lille")
    assert o.salary_text == "De 60 000 € à 65 000 € par an" and o.remote == "oui"
    assert o.url.startswith("https://cts.indeed.com/v3/") and o.source == "indeed_mail"
    assert "Description de l'entreprise" in o.description and o.published_at == "2026-12-20T21:49:09Z"


def test_indeed_manager_est_exclu_par_le_filtre_de_titre():
    offers, _ = scan(IND)
    r = base_cfg(titre_exclu=["manager"])["recherche"]
    assert prefilter(offers, r, NOW) == []


def test_les_deux_sources_passent_le_filtre_et_dedupe():
    offers, _ = scan(MJ, IND, MJ)  # le même mail reçu deux fois
    assert len(offers) == 11 and len(dedupe(offers)) == 6
    r = base_cfg(titre_requis=["technicien"])["recherche"]
    assert len(prefilter(dedupe(offers), r, NOW)) == 5


# ---------------------------------------------------------------- sécurité

def test_lecture_seule_et_aucune_ecriture():
    scan(MJ)
    assert ("select", "INBOX", True) in FakeImap.log
    cmds = {e[0] for e in FakeImap.log}
    assert cmds <= {"connect", "login", "select", "search", "fetch", "logout"}
    assert all("PEEK" in e[2] for e in FakeImap.log if e[0] == "fetch")  # ne marque rien comme lu


def test_recherche_limitee_a_la_periode():
    scan(MJ)
    assert ("search", "SINCE", "07-Dec-2026") in FakeImap.log


def _sans_dkim(raw):
    return raw.replace(b"dkim=pass", b"dkim=fail")


def test_dkim_absent_mail_rejete_et_non_telecharge():
    offers, warnings = scan(_sans_dkim(MJ))
    assert offers == [] and "DKIM non attesté par mx.infomaniak.com" in warnings[0]
    assert not any(e[0] == "fetch" and "HEADER" not in e[2] for e in FakeImap.log)  # corps jamais lu


def test_dkim_atteste_par_un_autre_serveur_est_ignore():
    forged = MJ.replace(b"mx.infomaniak.com; dkim=pass", b"mx.pirate.example; dkim=pass")
    offers, warnings = scan(forged)
    assert offers == [] and warnings


def test_dkim_d_un_autre_domaine_refuse():
    forged = MJ.replace(b"header.i=@meteojob.com", b"header.i=@evil.example")
    assert scan(forged)[0] == []


def test_expediteur_inconnu_ignore():
    spoof = MJ.replace(b"ne-pas-repondre@meteojob.com", b"ne-pas-repondre@meteojob.com.evil.example")
    offers, warnings = scan(spoof)
    assert offers == [] and any("aucun mail Indeed/Meteojob" in w for w in warnings)


def test_liens_hors_domaine_supprimes():
    assert ma._url_ok("https://cts.indeed.com/v3/x", ma.INDEED)
    assert not ma._url_ok("http://cts.indeed.com/v3/x", ma.INDEED)
    assert not ma._url_ok("https://indeed.com.evil.example/x", ma.INDEED)
    assert not ma._url_ok("https://evilindeed.com/x", ma.INDEED)
    piege = IND.replace(b"https://cts.indeed.com/v3/FAKE1/TRACK", b"https://evil.example/x")
    assert scan(piege)[0] == []


def test_mail_trop_gros_non_telecharge():
    cfg = base_cfg()
    cfg["alertes_mail"] = {"taille_max_ko": 1}
    offers, warnings = scan(MJ, cfg=cfg)
    assert offers == [] and "trop gros" in warnings[0]


def test_format_inconnu_signale_sans_planter(monkeypatch):
    monkeypatch.setattr(ma, "MJ_JOB", __import__("re").compile(r"^https://www\.meteojob\.com/emplois/(\d+)"))
    offers, warnings = scan(MJ)
    assert offers == [] and "aucune offre reconnue" in warnings[0]


def test_mail_ancien_illisible_non_signale():
    _, warnings = scan(_sans_dkim(MJ), now=NOW + timedelta(days=5))
    assert warnings == []  # seul un mail récent (3 jours) est signalé


def test_boite_sans_alerte_signalee():
    FakeImap.mails = []
    assert "aucun mail Indeed/Meteojob" in scan()[1][0]


def test_echec_de_connexion_sans_fuite_du_mot_de_passe():
    FakeImap.mails, FakeImap.fail_login = [MJ], True
    with pytest.raises(SourceError) as exc:
        ma.fetch(base_cfg(), ENV, now=NOW, imap_cls=FakeImap)
    assert "MOT-DE-PASSE" not in str(exc.value) and "error" in str(exc.value)


def test_texte_nettoye():
    assert ma._clean("a\u202fb\u00a0c\x00\u200bd  e") == "a b cd e"
    assert len(ma._clean("x" * 999, 50)) == 50


# ---------------------------------------------------------------- intégration run

def test_run_integre_la_source_mail_une_seule_fois():
    FakeImap.mails, FakeImap.fail_login = [MJ, IND], False
    cfg = base_cfg(titre_requis=["technicien"])
    cfg["sources"] = {"mail_alertes": True}

    class Src:
        NAME, ENV, ONCE = ma.NAME, ma.ENV, True
        calls = 0

        @staticmethod
        def fetch(c, env):
            Src.calls += 1
            return ma.fetch(c, env, now=NOW, imap_cls=FakeImap)

    sent = []
    res = run(cfg, ENV, Store(":memory:"), sources={"mail_alertes": Src}, send_fn=sent.append,
              cv_text=None, now=NOW, sleep=lambda s: None)
    assert Src.calls == 1 and res["found"] == 6 and res["new"] == 5 and res["ok"]
    assert "MOT-DE-PASSE" not in res["summary"]


def test_run_erreur_imap_est_rapportee_sans_secret():
    FakeImap.fail_login = True
    cfg = base_cfg()
    cfg["sources"] = {"mail_alertes": True}

    class Src:
        NAME, ENV, ONCE = ma.NAME, ma.ENV, True

        @staticmethod
        def fetch(c, env):
            return ma.fetch(c, env, now=NOW, imap_cls=FakeImap)

    res = run(cfg, ENV, Store(":memory:"), sources={"mail_alertes": Src}, send_fn=lambda t: None,
              cv_text=None, now=NOW, sleep=lambda s: None)
    assert not res["ok"] and "mail_alertes" in res["errors"] and "MOT-DE-PASSE" not in str(res)
    FakeImap.fail_login = False


def test_mot_de_passe_avec_accent_passe_par_authenticate_utf8():
    FakeImap.mails, FakeImap.fail_login = [MJ], False
    env = {"ALERTES_IMAP_USER": "alertes@exemple.test", "ALERTES_IMAP_PASSWORD": "mdp-ù-é"}
    offers, _ = ma.fetch(base_cfg(), env, now=NOW, imap_cls=FakeImap)
    assert len(offers) == 5
    assert ("authenticate", "PLAIN", "\0alertes@exemple.test\0mdp-ù-é".encode("utf-8")) in FakeImap.log


# ---------------------------------------------------------------- récapitulatif Indeed (12 offres, toute la France)

def _cfg_zones(*zones):
    cfg = base_cfg()
    cfg["alertes_mail"] = {"zones": list(zones)}
    return cfg


def test_recap_indeed_douze_offres_sans_filtre_de_zone():
    offers, warnings = scan(RECAP, cfg=_cfg_zones())
    assert warnings == [] and len(offers) == 12
    a = offers[0]
    assert (a.title, a.company, a.location) == ("Technicien informatique H/F", "Groupe Althays", "Annecy")
    assert a.salary_text == "De 31 000 € à 36 000 €  par an".replace("  ", " ")
    assert "permis B" in a.description and a.url.startswith("https://fr.indeed.com/pagead/clk/")
    assert offers[3].contract == "alternance" and offers[9].salary_text == "De 27 000 € à 31 000 € par an"
    assert offers[6].salary_text == "2 200 € par mois"
    assert len({o.source_id for o in offers}) == 12 and all(o.source == "indeed_mail" for o in offers)


def test_recap_indeed_filtre_de_zone_par_defaut_ecarte_le_reste_de_la_france():
    offers, warnings = scan(RECAP)  # zones par défaut : 59, 62, Hauts-de-France
    assert [o.company for o in offers] == ["ISCOD", "Ecole Européenne du Numérique"]
    assert warnings == []


def test_recap_toutes_offres_hors_zone_n_est_pas_une_erreur():
    offers, warnings = scan(RECAP, cfg=_cfg_zones("62"))
    assert offers == [] and warnings == []


def test_zones():
    z = ["59", "62", "Hauts-de-France"]
    assert ma.dans_zones("Lille (59)", "inconnu", z) and ma.dans_zones("59800 Lille", "inconnu", z)
    assert ma.dans_zones("Lens (62)", "inconnu", z) and ma.dans_zones("Hauts-de-France", "inconnu", z)
    assert not ma.dans_zones("Annecy (74)", "inconnu", z) and not ma.dans_zones("75009 Paris", "inconnu", z)
    assert not ma.dans_zones("Lyon (69)", "inconnu", z)
    assert ma.dans_zones("Strasbourg (67)", "oui", z)  # télétravail
    assert ma.dans_zones(None, "inconnu", z) and ma.dans_zones("Paris", "inconnu", [])


def test_mail_de_service_ignore_sans_avertissement():
    conf = MJ.replace(b"Subject: ADECCO recrute un Technicien Informatique (h/f)",
                      b"Subject: Confirmez votre nouvelle adresse email sur Indeed avec le code : 108752")
    offers, warnings = scan(conf)
    assert offers == [] and warnings == []
    assert not any(e[0] == "fetch" and "HEADER" not in e[2] for e in FakeImap.log)  # corps jamais lu


def test_sujet_normal_avec_confirme_n_est_pas_ignore():
    assert not ma.IGNORER_SUJET.search("Technicien confirmé H/F chez Exemple")
    assert ma.IGNORER_SUJET.search("Bienvenue sur Indeed")
