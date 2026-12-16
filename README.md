# job-agent

Recherche d'offres d'emploi quotidienne, score par rapport au CV (Ollama local), résumé Telegram.
Spécification : `SPEC.md`. Règle du dépôt : jamais de clé, de CV, de base de données ni de `config.yml` personnel dans Git (voir `.gitignore`).

## Installation (sur la machine qui fait tourner l'agent)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yml config.yml      # puis compléter lieux et modèle
cp .env.example .env && chmod 600 .env  # puis renseigner les clés (jamais dans Git)
mkdir -p data && cp /chemin/vers/cv.txt data/cv.txt   # CV en texte brut
```

## Commandes

| Commande | Rôle |
|---|---|
| `python -m jobagent check` | vérifie réglages, CV, chaque source, Ollama, Telegram (OK/KO, aucun secret affiché) |
| `python -m jobagent run` | recherche, score, résumé Telegram (c'est ce que lance le cron) |
| `python -m jobagent test-telegram` | envoie un message de test (affiche la raison exacte en cas d'échec) |
| `python -m jobagent resume --jours 2` | renvoie le résumé des offres récentes |
| `python -m jobagent nettoyer -v` | écarte les offres enregistrées qui ne respectent plus les règles de titre |
| `python -m jobagent sources` | pour chaque source : activée ? clé présente (oui/NON) ? dernier succès, dernière erreur |
| `python -m jobagent liste -n 20` | dernières offres enregistrées, avec score et statut |
| `python -m jobagent preparer ID` / `preparer --auto` | prépare un brouillon de candidature (lettre, courriel, points du CV, questions) pour une offre, ou pour les meilleures offres sans brouillon |
| `python -m jobagent web` / `web-password` | page web de consultation (service `jobagent-web`) / définit son mot de passe |
| `python -m jobagent statut ID postulée` | change le statut d'une offre (nouvelle, vue, intéressante, écartée, postulée) |

## Ajouter un site qui utilise une clé d'API

1. Créer le module dans `jobagent/sources/` (modèle : `adzuna.py`) avec `NAME`, `ENV` (noms des variables) et `search(...)`.
2. L'ajouter dans `jobagent/sources/__init__.py` et dans `config.example.yml`.
3. Ajouter les noms de variables dans `.env.example` et dans `SECRET_NAMES` de `jobagent/util.py`.
4. Mettre la valeur dans `.env`, puis `python -m jobagent sources` confirme la présence de la clé et garde la trace des succès et erreurs.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Les tests utilisent des réponses d'API fictives, aucun accès réseau. Les premiers essais réels (vraies clés, Ollama, Telegram) se font avec `check`.

## Entreprises qui recrutent (La Bonne Boîte)

Page « Entreprises » : choisir un métier (code ROME) et un lieu (code INSEE), puis « Chercher ». Source : API La Bonne Boîte v2
de France Travail (même client OAuth2 que les offres, scope `api_labonneboitev2 search office`, accès libre sur francetravail.io).
La licence exige qu'un appel corresponde à une demande d'un utilisateur : la recherche ne part donc **que sur clic**, jamais en tâche planifiée.
« Candidature spontanée » crée une entrée (source `labonneboite`, statut « intéressante ») et réutilise la fiche, le journal et les brouillons.
Réglages : bloc `entreprises:` de `config.yml`.

## Rappels et copie de la base (phase 2c)

- **Relances** : une offre « postulée » sans changement de statut depuis `relances.delai_jours` (10 par défaut) apparaît en tête de la page « À traiter » et dans le résumé Telegram le jour où elle atteint le délai, puis chaque semaine. Pour l'arrêter : la passer en « réponse » ou « sans suite » sur sa fiche.
- **Copie de la base** : à la fin de chaque `run` (donc chaque matin), `data/jobs.db` est copiée dans `data/sauvegardes/jobs-AAAAMMJJ.db` (API de sauvegarde de SQLite, contrôle d'intégrité, droits 600, `sauvegarde.garder` copies conservées). À la main : `python3 -m jobagent sauvegarder`. Restaurer = arrêter `jobagent-web`, remplacer `data/jobs.db` par une copie, redémarrer.
