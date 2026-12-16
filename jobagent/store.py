import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from .models import dedupe_key, url_key
from .util import iso, parse_dt, utcnow

STATUTS = ("nouvelle", "vue", "intéressante", "écartée", "postulée", "réponse", "sans suite", "refusée")
SUIVIS = ("postulée", "réponse", "sans suite", "refusée")  # offres qui apparaissent dans « Candidatures »

SCHEMA = """
CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL, source_id TEXT NOT NULL,
    url TEXT NOT NULL, url_key TEXT NOT NULL, dedupe_key TEXT NOT NULL,
    title TEXT NOT NULL, company TEXT, location TEXT,
    remote TEXT, contract TEXT, salary_text TEXT, published_at TEXT, description TEXT,
    first_seen_at TEXT NOT NULL,
    score INTEGER, pourquoi TEXT, details_json TEXT, cv_hash TEXT,
    statut TEXT NOT NULL DEFAULT 'nouvelle', erreur TEXT,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_offers_url ON offers (url_key);
CREATE INDEX IF NOT EXISTS idx_offers_dedupe ON offers (dedupe_key);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, ok INTEGER,
    found INTEGER, new INTEGER, scored INTEGER, notes_json TEXT
);
CREATE TABLE IF NOT EXISTS suivi (
    id INTEGER PRIMARY KEY, offer_id INTEGER NOT NULL, quand TEXT NOT NULL, statut TEXT NOT NULL, note TEXT
);
CREATE INDEX IF NOT EXISTS idx_suivi_offre ON suivi (offer_id);
CREATE TABLE IF NOT EXISTS brouillons (
    id INTEGER PRIMARY KEY, offer_id INTEGER NOT NULL, version INTEGER NOT NULL,
    objet TEXT, lettre TEXT, mail TEXT, points_cv TEXT, questions TEXT, avertissements TEXT,
    modele TEXT, prompt_version TEXT, cree_le TEXT NOT NULL, edite INTEGER NOT NULL DEFAULT 0,
    UNIQUE (offer_id, version)
);
CREATE TABLE IF NOT EXISTS source_status (
    source TEXT PRIMARY KEY, last_ok_at TEXT, last_count INTEGER,
    last_error_at TEXT, last_error TEXT
);
"""


class Store:
    def __init__(self, path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # migration d'une base créée avant la phase 2a : date du dernier changement de statut
        if "statut_le" not in [r[1] for r in self.db.execute("PRAGMA table_info(offers)")]:
            self.db.execute("ALTER TABLE offers ADD COLUMN statut_le TEXT")
            self.db.commit()

    def close(self):
        self.db.close()

    # --- offres ---------------------------------------------------------
    def is_known(self, offer):
        row = self.db.execute(
            "SELECT 1 FROM offers WHERE (source=? AND source_id=?) OR url_key=? OR dedupe_key=? LIMIT 1",
            (offer.source, offer.source_id, url_key(offer.url), dedupe_key(offer)),
        ).fetchone()
        return row is not None

    def add(self, offer, seen_at):
        d = asdict(offer)
        cur = self.db.execute(
            """INSERT INTO offers (source, source_id, url, url_key, dedupe_key, title, company, location,
               remote, contract, salary_text, published_at, description, first_seen_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (d["source"], d["source_id"], d["url"], url_key(d["url"]), dedupe_key(offer), d["title"],
             d["company"], d["location"], d["remote"], d["contract"], d["salary_text"],
             d["published_at"], d["description"], seen_at),
        )
        self.db.commit()
        return cur.lastrowid

    def trouver(self, source, source_id):
        row = self.db.execute("SELECT id FROM offers WHERE source=? AND source_id=?", (source, source_id)).fetchone()
        return row["id"] if row else None

    def get(self, offer_id):
        row = self.db.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
        return dict(row) if row else None

    def get_many(self, ids):
        return [self.get(i) for i in ids]

    def to_score(self, cv_hash, limit, since):
        rows = self.db.execute(
            """SELECT * FROM offers WHERE statut='nouvelle' AND first_seen_at >= ?
               AND (score IS NULL OR cv_hash IS NOT ?) ORDER BY first_seen_at DESC, id DESC LIMIT ?""",
            (since, cv_hash, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_score(self, offer_id, result, cv_hash):
        details = {"points_forts": result.get("points_forts", []), "manques": result.get("manques", [])}
        self.db.execute(
            "UPDATE offers SET score=?, pourquoi=?, details_json=?, cv_hash=?, erreur=NULL WHERE id=?",
            (result["score"], result["pourquoi"], json.dumps(details, ensure_ascii=False), cv_hash, offer_id),
        )
        self.db.commit()

    def set_error(self, offer_id, message):
        self.db.execute("UPDATE offers SET erreur=? WHERE id=?", (message[:300], offer_id))
        self.db.commit()

    def set_statut(self, offer_id, statut, note=None, quand=None):
        """Change le statut, date le changement et le garde dans le journal (table suivi)."""
        if statut not in STATUTS:
            raise ValueError(f"statut inconnu : {statut} (attendu : {', '.join(STATUTS)})")
        quand = quand or iso(utcnow())
        cur = self.db.execute("UPDATE offers SET statut=?, statut_le=? WHERE id=?", (statut, quand, offer_id))
        if cur.rowcount == 1:
            self.db.execute("INSERT INTO suivi (offer_id, quand, statut, note) VALUES (?,?,?,?)",
                            (offer_id, quand, statut, (note or "").strip()[:300] or None))
        self.db.commit()
        return cur.rowcount == 1

    def historique(self, offer_id):
        rows = self.db.execute("SELECT * FROM suivi WHERE offer_id=? ORDER BY id DESC", (offer_id,)).fetchall()
        return [dict(r) for r in rows]

    def candidatures(self):
        """Offres sur lesquelles on a postulé (ou qui ont reçu une réponse), la plus récente d'abord."""
        marques = ",".join("?" * len(SUIVIS))
        rows = self.db.execute(
            f"""SELECT o.*,
                (SELECT quand FROM suivi s WHERE s.offer_id=o.id AND s.statut='postulée' ORDER BY s.id DESC LIMIT 1) AS postule_le,
                (SELECT note FROM suivi s WHERE s.offer_id=o.id AND s.statut='postulée' ORDER BY s.id DESC LIMIT 1) AS note_postule,
                (SELECT note FROM suivi s WHERE s.offer_id=o.id AND s.statut!='postulée' ORDER BY s.id DESC LIMIT 1) AS note_reponse
                FROM offers o WHERE o.statut IN ({marques})
                ORDER BY postule_le IS NULL, postule_le DESC, o.id DESC""", SUIVIS).fetchall()
        return [dict(r) for r in rows]

    def relances(self, delai_jours, now=None):
        """Candidatures « postulée » sans changement de statut depuis au moins `delai_jours` jours (plus anciennes d'abord)."""
        maintenant = now or utcnow()
        sortie = []
        for r in self.db.execute("SELECT * FROM offers WHERE statut='postulée'").fetchall():
            o = dict(r)
            depuis = parse_dt(o.get("statut_le"))
            if depuis is None:
                continue
            o["jours"] = (maintenant - depuis).days
            if o["jours"] >= delai_jours:
                sortie.append(o)
        return sorted(sortie, key=lambda o: -o["jours"])

    def nouvelles(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM offers WHERE statut='nouvelle'")]

    def since(self, iso_date):
        rows = self.db.execute(
            "SELECT * FROM offers WHERE first_seen_at >= ? AND statut != 'écartée' ORDER BY first_seen_at DESC, id DESC", (iso_date,)
        ).fetchall()
        return [dict(r) for r in rows]

    def latest(self, n):
        rows = self.db.execute(
            "SELECT * FROM offers ORDER BY first_seen_at DESC, id DESC LIMIT ?", (n,)
        ).fetchall()
        return [dict(r) for r in rows]

    # --- exécutions et sources ------------------------------------------
    def record_run(self, started, finished, ok, found, new, scored, notes):
        self.db.execute(
            "INSERT INTO runs (started_at, finished_at, ok, found, new, scored, notes_json) VALUES (?,?,?,?,?,?,?)",
            (started, finished, int(ok), found, new, scored, json.dumps(notes, ensure_ascii=False)),
        )
        self.db.commit()

    def source_ok(self, source, count, at):
        self.db.execute(
            """INSERT INTO source_status (source, last_ok_at, last_count) VALUES (?,?,?)
               ON CONFLICT(source) DO UPDATE SET last_ok_at=excluded.last_ok_at, last_count=excluded.last_count""",
            (source, at, count),
        )
        self.db.commit()

    def source_error(self, source, message, at):
        self.db.execute(
            """INSERT INTO source_status (source, last_error_at, last_error) VALUES (?,?,?)
               ON CONFLICT(source) DO UPDATE SET last_error_at=excluded.last_error_at, last_error=excluded.last_error""",
            (source, at, message[:300]),
        )
        self.db.commit()

    def sources_status(self):
        return {r["source"]: dict(r) for r in self.db.execute("SELECT * FROM source_status")}

    # --- consultation (page web) ----------------------------------------
    def a_traiter(self, seuil, limit=100):
        rows = self.db.execute(
            """SELECT * FROM offers WHERE statut IN ('nouvelle','vue','intéressante') AND score >= ?
               ORDER BY score DESC, first_seen_at DESC, id DESC LIMIT ?""", (seuil, limit)).fetchall()
        return [dict(r) for r in rows]

    def sans_score(self, limit=20):
        rows = self.db.execute(
            """SELECT * FROM offers WHERE statut='nouvelle' AND score IS NULL
               ORDER BY first_seen_at DESC, id DESC LIMIT ?""", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def rechercher(self, statut=None, score_min=None, source=None, texte=None, limit=50, offset=0, societe=None):
        """Retourne (lignes, total). Tous les critères sont facultatifs et passés en paramètres SQL."""
        where, args = [], []
        if statut:
            where.append("statut=?"); args.append(statut)
        if score_min is not None:
            where.append("score >= ?"); args.append(score_min)
        if source:
            where.append("source=?"); args.append(source)
        if societe:
            where.append("company=?"); args.append(societe)
        if texte:
            like = "%" + texte.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(title LIKE ? ESCAPE '\\' OR company LIKE ? ESCAPE '\\' OR location LIKE ? ESCAPE '\\')")
            args += [like, like, like]
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.db.execute("SELECT COUNT(*) FROM offers" + clause, args).fetchone()[0]
        rows = self.db.execute(
            "SELECT * FROM offers" + clause + " ORDER BY first_seen_at DESC, id DESC LIMIT ? OFFSET ?",
            args + [limit, offset]).fetchall()
        return [dict(r) for r in rows], total

    def compte_par_statut(self):
        return {r[0]: r[1] for r in self.db.execute("SELECT statut, COUNT(*) FROM offers GROUP BY statut")}

    def sources_connues(self):
        return [r[0] for r in self.db.execute("SELECT DISTINCT source FROM offers ORDER BY source")]

    def dernieres_executions(self, n=10):
        rows = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        return [dict(r) for r in rows]

    def groupes(self, par):
        """Regroupe les offres non écartées par source ou par société : (nom, nombre, meilleur score, nouvelles)."""
        colonne = {"source": "source", "societe": "company"}[par]
        rows = self.db.execute(
            f"""SELECT {colonne} AS nom, COUNT(*) AS total, MAX(score) AS meilleur,
                SUM(statut='nouvelle') AS nouvelles FROM offers WHERE statut != 'écartée'
                GROUP BY {colonne} ORDER BY meilleur IS NULL, meilleur DESC, total DESC, nom""").fetchall()
        return [dict(r) for r in rows]

    # --- brouillons de candidature (phase 2b) ----------------------------
    def add_brouillon(self, offer_id, d, edite=False, quand=None):
        """Enregistre une nouvelle version du brouillon (les anciennes sont conservées). Retourne le numéro de version."""
        version = (self.db.execute("SELECT MAX(version) FROM brouillons WHERE offer_id=?", (offer_id,)).fetchone()[0] or 0) + 1
        self.db.execute(
            """INSERT INTO brouillons (offer_id, version, objet, lettre, mail, points_cv, questions, avertissements,
               modele, prompt_version, cree_le, edite) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (offer_id, version, d.get("objet", ""), d.get("lettre", ""), d.get("mail", ""), d.get("points_cv", ""),
             d.get("questions", ""), d.get("avertissements", ""), d.get("modele", ""), d.get("prompt_version", ""),
             quand or iso(utcnow()), int(bool(edite))))
        self.db.commit()
        return version

    def brouillon(self, offer_id, version=None):
        if version is None:
            row = self.db.execute("SELECT * FROM brouillons WHERE offer_id=? ORDER BY version DESC LIMIT 1", (offer_id,)).fetchone()
        else:
            row = self.db.execute("SELECT * FROM brouillons WHERE offer_id=? AND version=?", (offer_id, version)).fetchone()
        return dict(row) if row else None

    def versions_brouillon(self, offer_id):
        rows = self.db.execute("SELECT version, cree_le, edite FROM brouillons WHERE offer_id=? ORDER BY version DESC", (offer_id,))
        return [dict(r) for r in rows]

    def a_preparer(self, seuil, limit):
        """Offres au-dessus du seuil, encore à traiter, qui n'ont pas de brouillon (meilleur score d'abord)."""
        if limit <= 0:
            return []
        rows = self.db.execute(
            """SELECT * FROM offers WHERE statut IN ('nouvelle','vue','intéressante') AND score >= ?
               AND NOT EXISTS (SELECT 1 FROM brouillons b WHERE b.offer_id = offers.id)
               ORDER BY score DESC, first_seen_at DESC, id DESC LIMIT ?""", (seuil, limit)).fetchall()
        return [dict(r) for r in rows]

    def brouillons_auto_depuis(self, iso_date):
        return self.db.execute("SELECT COUNT(*) FROM brouillons WHERE edite=0 AND cree_le >= ?", (iso_date,)).fetchone()[0]

    def avec_brouillon(self):
        return {r[0] for r in self.db.execute("SELECT DISTINCT offer_id FROM brouillons")}
