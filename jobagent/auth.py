"""Authentification de la page web : mot de passe haché (scrypt), session signée, jeton anti-CSRF, limitation des essais.

Bibliothèque standard uniquement. Aucun secret n'est écrit dans un journal ni affiché.
"""
import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

N, R, P = 2 ** 14, 8, 1
MIN_LONGUEUR = 12


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def hash_password(password):
    """Retourne « scrypt$N$r$p$sel$empreinte » (le mot de passe n'est jamais stocké)."""
    if len(password) < MIN_LONGUEUR:
        raise ValueError(f"mot de passe trop court (minimum {MIN_LONGUEUR} caractères)")
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(dk)}"


def verify_password(password, stored):
    """Vrai si le mot de passe correspond. Faux pour toute valeur stockée absente ou illisible."""
    try:
        algo, n, r, p, salt, expected = (stored or "").split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                            n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


def load_secret(path):
    """Lit (ou crée, droits 600) la clé qui signe les sessions. Changer ce fichier déconnecte tout le monde."""
    p = Path(path)
    if p.exists() and p.stat().st_size >= 32:
        return p.read_bytes()
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


class Sessions:
    def __init__(self, secret, duree_s=12 * 3600):
        self.secret, self.duree = secret, duree_s

    def _sig(self, texte):
        return hmac.new(self.secret, texte.encode(), hashlib.sha256).hexdigest()

    def create(self, now):
        exp, nonce = int(now + self.duree), secrets.token_hex(12)
        base = f"{exp}.{nonce}"
        return f"{base}.{self._sig(base)}"

    def verify(self, value, now):
        """Retourne le nonce de la session si elle est valide et non expirée, sinon None."""
        try:
            exp, nonce, sig = (value or "").split(".")
            if not hmac.compare_digest(sig, self._sig(f"{exp}.{nonce}")) or int(exp) < now:
                return None
        except (ValueError, TypeError):
            return None
        return nonce

    def csrf(self, nonce):
        return self._sig("csrf." + nonce)[:32]

    def csrf_ok(self, nonce, token):
        return bool(nonce) and hmac.compare_digest(self.csrf(nonce), token or "")


class Limiteur:
    """Bloque une source après trop d'échecs de connexion (5 en 10 minutes)."""

    def __init__(self, max_echecs=5, fenetre_s=600):
        self.max, self.fenetre, self.echecs = max_echecs, fenetre_s, {}

    def _recents(self, cle, now):
        liste = [t for t in self.echecs.get(cle, []) if now - t < self.fenetre]
        self.echecs[cle] = liste
        return liste

    def bloque(self, cle, now):
        return len(self._recents(cle, now)) >= self.max

    def echec(self, cle, now):
        self._recents(cle, now).append(now)

    def reussite(self, cle):
        self.echecs.pop(cle, None)
