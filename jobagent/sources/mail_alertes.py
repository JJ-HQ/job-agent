"""Alertes e-mail (Indeed, Meteojob) lues dans une boîte IMAP dédiée, en LECTURE SEULE.

Principes de sécurité :
- les mails sont des données non fiables : aucun lien n'est ouvert, aucune image chargée, aucun script exécuté ;
- la boîte est ouverte en lecture seule (rien n'est marqué lu, déplacé ni supprimé) ;
- un mail n'est téléchargé en entier que si son expéditeur est un site connu ET si le serveur de
  réception (authserv) atteste une signature DKIM valide de ce site ;
- seuls les liens vers les domaines du site sont conservés ; les paramètres personnels (jeton `auth`,
  suivi `utm_*`) des liens Meteojob sont retirés.
"""
import email
import hashlib
import imaplib
import re
import ssl
from datetime import timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..errors import SourceError
from ..models import Offer, detect_contract, detect_remote
from ..util import iso, norm, utcnow

NAME = "mail_alertes"
ENV = ("ALERTES_IMAP_USER", "ALERTES_IMAP_PASSWORD")
ONCE = True  # lit la boîte une seule fois par exécution (pas une requête par intitulé/lieu)

DEFAULTS = {
    "serveur": "mail.infomaniak.com",
    "port": 993,
    "dossier": "INBOX",
    "max_mails": 100,
    "taille_max_ko": 1500,
    "authserv": "mx.infomaniak.com",   # seul le serveur de réception est cru sur DKIM
    "exiger_dkim": True,
    # Les récapitulatifs Indeed couvrent toute la France : on ne garde que ces zones (département = 2 chiffres,
    # ou nom de région/ville), plus les offres en télétravail et celles sans lieu.
    "zones": ["59", "62", "Hauts-de-France"],
}
IGNORER_SUJET = re.compile(r"^confirm(ez|ation)\b|code\s*:|mot de passe|bienvenue|nouvelle adresse|v[ée]rifi", re.I)
MOIS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
JOURS_ALERTE = 3  # un mail reconnu mais illisible n'est signalé que s'il est récent


# ---------------------------------------------------------------- texte

def _clean(text, limit=300):
    text = (text or "").replace("\u00a0", " ").replace("\u202f", " ")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u2028\u2029\ufeff]", "", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _ville(lieu):
    """« 59800 Lille » ou « Lille (59) » -> « Lille » (même forme que les autres sources)."""
    lieu = re.sub(r"^\d{5}\s+", "", _clean(lieu))
    return re.sub(r"\s*\(\d{1,3}[AB]?\)\s*$", "", lieu) or None


def _domaine_ok(host, domaines):
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domaines)


def _url_ok(url, domaines):
    parts = urlsplit((url or "").strip())
    return parts.scheme == "https" and _domaine_ok(parts.hostname, domaines)


class _Html(HTMLParser):
    """Aplatit un HTML en textes ordonnés et en liens (avec les textes qu'ils contiennent)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.texts, self.anchors, self._open, self._skip = [], [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head", "title"):
            self._skip += 1
        elif tag == "a":
            self._open.append({"href": dict(attrs).get("href") or "", "texts": []})

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head", "title"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._open:
            self.anchors.append(self._open.pop())

    def handle_data(self, data):
        text = _clean(data, 1000)
        if text and not self._skip:
            self.texts.append(text)
            if self._open:
                self._open[-1]["texts"].append(text)


def _html(source):
    parser = _Html()
    try:
        parser.feed(source or "")
        parser.close()
    except Exception:  # HTML malformé : on garde ce qui a été lu
        pass
    return parser


# ---------------------------------------------------------------- Meteojob

METEOJOB = ("meteojob.com",)
MJ_JOB = re.compile(r"^https://(?:www\.)?meteojob\.com/jobs/(\d+)")
MJ_LIEU = re.compile(r"\(\d{1,3}[AB]?\)\s*$")
MJ_CONTRAT = re.compile(r"^(CDI|CDD|int[ée]rim|stage|alternance|apprentissage|contrat|freelance|ind[ée]pendant|"
                        r"franchise|saisonnier|temps)", re.I)


def parse_meteojob(html, texte=None):
    """Une offre par lien /jobs/<id> ; le lien « titre » contient titre, entreprise, lieu, contrat, salaire."""
    best = {}
    for a in _html(html).anchors:
        m = MJ_JOB.match(a["href"].strip())
        if m and len(a["texts"]) > len(best.get(m.group(1), [])):
            best[m.group(1)] = a["texts"]
    offers = []
    for job_id, texts in best.items():
        if len(texts) < 2:
            continue
        title, company, rest = _clean(texts[0], 200), _clean(texts[1], 120), texts[2:]
        lieu = next((t for t in rest if MJ_LIEU.search(t)), None)
        contrat = next((t for t in rest if MJ_CONTRAT.match(t)), None)
        salaire = next((t for t in rest if "€" in t), None)
        if not title:
            continue
        parts = [f"Contrat : {_clean(contrat)}" if contrat else "", f"Salaire : {_clean(salaire)}" if salaire else ""]
        offers.append(Offer(
            source="meteojob_mail", source_id=f"mj-{job_id}",
            url=f"https://www.meteojob.com/jobs/{job_id}",  # sans jeton personnel ni suivi
            title=title, company=company or "Entreprise inconnue", location=_ville(lieu),
            contract=detect_contract(contrat, title), salary_text=_clean(salaire) if salaire else None,
            description=" · ".join(p for p in parts if p) or None,
        ))
        offers[-1].lieu_brut = _clean(lieu) if lieu else None
    return offers


# ---------------------------------------------------------------- Indeed

INDEED = ("indeed.com",)
IN_VOIR = re.compile(r"^Voir l'emploi\s*:\s*(https://\S+)\s*$", re.I)
IN_LABEL = re.compile(r"^(Salaire|Type de poste|Environnements? de travail)\s*:\s*(.+)$", re.I)


IN_URL = re.compile(r"^https://(?:[a-z]+\.)?indeed\.com/\S+$", re.I)
IN_BADGES = {"employeur réactif", "candidature simplifiée", "candidature simplifiee"}


def _offre_indeed(title, company, lieu, salaire, poste, env_travail, desc, url):
    title, company = _clean(title, 200), _clean(company, 120)
    offre = Offer(
        source="indeed_mail",
        source_id="in-" + hashlib.sha1(f"{company}|{title}|{lieu}".encode()).hexdigest()[:16],
        url=url, title=title, company=company or "Entreprise inconnue", location=_ville(lieu),
        remote=detect_remote(title, env_travail),  # pas l'extrait : « prise en main à distance » n'est pas du télétravail
        contract=detect_contract(poste, title, desc),
        salary_text=_clean(salaire) if salaire else None,
        description=_clean(" · ".join(x for x in (
            f"Type de poste : {poste}" if poste else "", f"Environnement : {env_travail}" if env_travail else "", desc) if x), 1500) or None,
    )
    offre.lieu_brut = _clean(lieu) if lieu else None  # avec le département, pour le filtre de zone
    return offre


def _recap_indeed(lignes):
    """Récapitulatif (plusieurs offres) : paragraphes « titre / Entreprise - Lieu / salaire / badges / extrait »
    suivis d'un paragraphe réduit à un lien indeed.com."""
    paragraphes, courant = [], []
    for ligne in lignes + [""]:
        if ligne:
            courant.append(ligne)
        elif courant:
            paragraphes.append(courant)
            courant = []
    offers = []
    for k in range(len(paragraphes) - 1):
        bloc, suivant = paragraphes[k], paragraphes[k + 1]
        if len(suivant) != 1 or not IN_URL.match(suivant[0]) or len(bloc) < 2 or " - " not in bloc[1]:
            continue
        company, _, lieu = bloc[1].rpartition(" - ")
        reste = bloc[2:]
        salaire = next((l for l in reste if "€" in l and len(l) < 80), None)
        extrait = " ".join(l for l in reste if l != salaire and l.lower() not in IN_BADGES)[:600]
        offers.append(_offre_indeed(bloc[0], company, lieu, salaire, "", "", extrait or None, suivant[0]))
    return offers


def parse_indeed(html, texte):
    """Deux formats : une seule offre (bloc juste avant « Voir l'emploi: <lien> ») ou récapitulatif de plusieurs."""
    lignes = [_clean(l, 1000) for l in (texte or "").replace("\r", "").split("\n")]
    descriptions = []
    textes = _html(html).texts
    for i, t in enumerate(textes):
        if t.lower().startswith("aperçu de la description") and i + 1 < len(textes):
            descriptions.append(textes[i + 1])
    offers = []
    for i, ligne in enumerate(lignes):
        m = IN_VOIR.match(ligne)
        if not m:
            continue
        bloc, j = [], i - 1
        while j >= 0 and not lignes[j]:  # lignes vides entre le bloc et le lien
            j -= 1
        while j >= 0 and lignes[j]:
            bloc.insert(0, lignes[j])
            j -= 1
        libres, etiquettes = [], {}
        for b in bloc:
            e = IN_LABEL.match(b)
            if e:
                etiquettes[e.group(1).lower().split()[0]] = e.group(2)
            else:
                libres.append(b)
        if len(libres) < 2:  # il faut au moins un titre et une entreprise
            continue
        desc = descriptions[len(offers)] if len(offers) < len(descriptions) else None
        offers.append(_offre_indeed(
            libres[0], libres[1], libres[2] if len(libres) > 2 else None, etiquettes.get("salaire"),
            etiquettes.get("type", ""), etiquettes.get("environnement") or etiquettes.get("environnements") or "",
            desc, m.group(1)))
    return offers or _recap_indeed(lignes)


SITES = {
    "meteojob": {"domaines": METEOJOB, "parse": parse_meteojob},
    "indeed": {"domaines": INDEED, "parse": parse_indeed},
}


def dans_zones(lieu_brut, remote, zones):
    """Garde l'offre si elle est en télétravail, sans lieu, ou dans une zone (département, région, ville)."""
    if not zones or remote == "oui" or not lieu_brut:
        return True
    t = " " + norm(lieu_brut) + " "
    for z in zones:
        z = str(z)
        if re.fullmatch(r"\d{2}[AB]?", z):
            if re.search(rf"\({z}\)", lieu_brut) or re.match(rf"{z}\d{{3}}\b", lieu_brut):
                return True
        elif " " + norm(z) + " " in t:
            return True
    return False


# ---------------------------------------------------------------- contrôle de l'expéditeur

def site_expediteur(msg):
    host = parseaddr(str(msg.get("From") or ""))[1].rpartition("@")[2].lower()
    for nom, site in SITES.items():
        if _domaine_ok(host, site["domaines"]):
            return nom
    return None


def dkim_atteste(msg, authserv, domaines):
    """Vrai si l'en-tête Authentication-Results ajouté par NOTRE serveur de réception indique
    dkim=pass pour un domaine du site (les en-têtes ajoutés plus tôt par un tiers sont ignorés)."""
    for h in msg.get_all("Authentication-Results") or []:
        sans_commentaires = re.sub(r"\([^)]*\)", " ", str(h))  # « (1024-bit key; secure) » contient un « ; »
        parts = [p.strip() for p in " ".join(sans_commentaires.split()).split(";")]
        if not parts or not parts[0] or parts[0].split()[0].lower() != authserv.lower():
            continue
        for p in parts[1:]:
            if re.match(r"dkim=pass\b", p, re.I):
                m = re.search(r"header\.(?:d|i)=(?:[^@\s;]*@)?([A-Za-z0-9.-]+)", p, re.I)
                if m and _domaine_ok(m.group(1), domaines):
                    return True
    return False


# ---------------------------------------------------------------- IMAP

def _imap_date(dt):
    return f"{dt.day:02d}-{MOIS[dt.month - 1]}-{dt.year}"


def _fetch_data(data):
    """Extrait (métadonnées, octets) de la réponse d'un FETCH."""
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            return item[0].decode("ascii", "replace"), item[1]
    return "", b""


def _identifier(conn, user, password):
    """LOGIN classique ; si l'identifiant ou le mot de passe contient un accent (non ASCII),
    authentification PLAIN en UTF-8."""
    try:
        conn.login(user, password)
    except UnicodeEncodeError:
        conn.authenticate("PLAIN", lambda _: f"\0{user}\0{password}".encode("utf-8"))


def _ouvrir(a, env, imap_cls):
    try:
        conn = imap_cls(a["serveur"], a["port"], ssl_context=ssl.create_default_context(), timeout=30)
        _identifier(conn, env["ALERTES_IMAP_USER"], env["ALERTES_IMAP_PASSWORD"])
        status, _ = conn.select(a["dossier"], readonly=True)
        if status != "OK":
            raise SourceError(f"IMAP : dossier « {a['dossier']} » introuvable")
        return conn
    except SourceError:
        raise
    except (imaplib.IMAP4.error, OSError, UnicodeError) as exc:
        raise SourceError(f"IMAP : connexion ou identification impossible ({type(exc).__name__})") from None


def scanner(cfg, env, now=None, imap_cls=imaplib.IMAP4_SSL):
    """Lit la boîte. Retourne (offres, comptes rendus par mail). Aucune écriture dans la boîte."""
    a = {**DEFAULTS, **(cfg.get("alertes_mail") or {})}
    now = now or utcnow()
    depuis = now - timedelta(days=cfg["recherche"]["anciennete_max_jours"])
    conn = _ouvrir(a, env, imap_cls)
    offers, rapports = [], []
    try:
        status, data = conn.search(None, "SINCE", _imap_date(depuis))
        if status != "OK":
            raise SourceError("IMAP : recherche impossible")
        numeros = (data[0] or b"").split()[-a["max_mails"]:]
        for num in numeros:
            rapport = {"site": None, "ok": False, "n": 0, "raison": "", "date": None, "sujet": ""}
            rapports.append(rapport)
            try:
                _, brut = conn.fetch(num, "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM DATE SUBJECT AUTHENTICATION-RESULTS)])")
                meta, entetes = _fetch_data(brut)
                head = email.message_from_bytes(entetes, policy=policy.default)
                rapport["sujet"] = _clean(str(head.get("Subject") or ""), 80)
                try:
                    date = parsedate_to_datetime(str(head.get("Date"))).astimezone(timezone.utc)
                except (TypeError, ValueError):
                    date = now
                rapport["date"] = date
                site = site_expediteur(head)
                rapport["site"] = site
                if not site:
                    rapport["raison"] = "expéditeur hors liste"
                    continue
                if IGNORER_SUJET.search(rapport["sujet"]):
                    rapport["raison"], rapport["ignore"] = "mail de service (ignoré)", True
                    continue
                if a["exiger_dkim"] and not dkim_atteste(head, a["authserv"], SITES[site]["domaines"]):
                    rapport["raison"] = f"DKIM non attesté par {a['authserv']}"
                    continue
                taille = re.search(r"RFC822\.SIZE (\d+)", meta)
                if taille and int(taille.group(1)) > a["taille_max_ko"] * 1024:
                    rapport["raison"] = "mail trop gros"
                    continue
                _, brut = conn.fetch(num, "(BODY.PEEK[])")
                msg = email.message_from_bytes(_fetch_data(brut)[1], policy=policy.default)
                html_part, text_part = msg.get_body(("html",)), msg.get_body(("plain",))
                html = html_part.get_content() if html_part else ""
                texte = text_part.get_content() if text_part else ""
                trouvees = SITES[site]["parse"](html, texte)
                domaines = SITES[site]["domaines"]
                trouvees = [o for o in trouvees if _url_ok(o.url, domaines)]
                avant = len(trouvees)
                trouvees = [o for o in trouvees if dans_zones(getattr(o, "lieu_brut", None), o.remote, a["zones"])]
                rapport["hors_zone"] = avant - len(trouvees)
                for o in trouvees:
                    o.published_at = iso(date)
                offers.extend(trouvees)
                rapport["ok"], rapport["n"] = bool(trouvees), len(trouvees)
                if not trouvees and avant:
                    rapport["ok"], rapport["raison"] = True, f"{avant} offre(s), toutes hors zone"
                elif not trouvees:
                    rapport["raison"] = "aucune offre reconnue (mise en page modifiée ?)"
            except SourceError:
                raise
            except Exception as exc:  # un mail illisible ne bloque pas les autres
                rapport["raison"] = f"illisible ({type(exc).__name__})"
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return offers, rapports


def fetch(cfg, env, now=None, imap_cls=imaplib.IMAP4_SSL):
    """Interface de la source. Retourne (offres, avertissements)."""
    now = now or utcnow()
    offers, rapports = scanner(cfg, env, now, imap_cls)
    recents = [r for r in rapports if r["date"] and r["date"] >= now - timedelta(days=JOURS_ALERTE)]
    warnings = []
    rejetes = [r for r in recents if r["site"] and not r["ok"] and r["raison"] and not r.get("ignore")]
    if rejetes:
        warnings.append(f"{len(rejetes)} mail(s) d'alerte non lu(s) : {rejetes[0]['raison']}")
    if not any(r["site"] for r in rapports):
        warnings.append("aucun mail Indeed/Meteojob dans la boîte sur la période")
    # un doublon d'une même offre reçue dans plusieurs mails est écarté plus loin (filtre.dedupe)
    return offers, warnings


def diagnostic(cfg, env, imap_cls=imaplib.IMAP4_SSL):
    """Pour « jobagent mail » : une ligne par mail, sans rien enregistrer."""
    offers, rapports = scanner(cfg, env, imap_cls=imap_cls)
    lignes = []
    for r in rapports:
        d = r["date"].strftime("%d/%m %H:%M") if r["date"] else "?"
        etat = (f"{r['n']} offre(s)" + (f", {r['hors_zone']} hors zone" if r.get("hors_zone") else "")) if r["ok"] and r["n"] else r["raison"]
        lignes.append(f"{d}  {r['site'] or '—':<9} {etat:<45} {r['sujet']}")
    lignes.append(f"Total : {len(offers)} offre(s) dans {len(rapports)} mail(s).")
    return lignes
