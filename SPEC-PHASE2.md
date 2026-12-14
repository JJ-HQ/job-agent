# job-agent : spécification de la phase 2 (tableau de bord et candidatures)

Statut : **à relire et valider avant tout code.** Choix déjà faits par le propriétaire (14/12/2026) : envoi à la main d'abord, puis par e-mail ; accès **local seulement** (`jobs.local`) ; brouillon complet (lettre, mail d'accompagnement, points du CV, questions d'entretien).

## 1. Objectif
Passer de « un résumé Telegram » à « un poste de pilotage » :
1. l'agent continue de chercher et de scorer (inchangé) ;
2. pour les offres qui valent la peine, il **prépare une candidature** (brouillon) avec le modèle local ;
3. le propriétaire ouvre une page web, relit, corrige, **valide** ;
4. chaque candidature garde une **trace** : offre, texte exact, version, dates, statut.
Rien ne part sans un clic explicite du propriétaire.

## 2. Principes
- Python standard uniquement (`http.server`, `sqlite3`, `hashlib`) : le conteneur n'a ni pip ni dépendance à ajouter, un seul programme de plus (`python -m jobagent web`), une seule base (`data/jobs.db`).
- **Le code décide, le modèle rédige** : sélection des offres, statuts, dates et envois sont du code ; le modèle ne produit que du texte.
- **Ne rien inventer** : le prompt n'autorise que des faits présents dans `data/cv.txt` (pas de diplôme, d'employeur ni de chiffre inventé) ; chaque brouillon est marqué « à relire ».
- **Local d'abord** : CV et candidatures ne quittent jamais le réseau, sauf l'envoi d'un e-mail validé (phase 2d).
- **Jamais exposé sur Internet** : accès par `https://jobs.local` (reverse-proxy) depuis le réseau de la maison ou Tailscale ; aucune route Cloudflare.
- Aucun secret dans le dépôt, la base, les journaux ou la page.

## 3. Phases (une à la fois, chacune validée avant la suivante)
| Phase | Contenu | Résultat visible |
|---|---|---|
| 2a | Page web protégée : liste des offres (score, statut, filtres), fiche d'une offre, boutons de statut (vue, intéressante, écartée, postulée), état des sources et des exécutions | consulter et trier sans la ligne de commande |
| 2b | Génération des brouillons (commande `preparer` + bouton « Préparer » + préparation automatique des meilleures offres après le `run`) ; édition et versions | un brouillon complet par offre |
| 2c | Validation et trace : statuts de candidature, historique des versions, export d'une candidature (texte), rappel des candidatures sans suite | « on valide quand ça en vaut la peine », avec preuve |
| 2d | Envoi par e-mail depuis la page (SMTP sortant, mot de passe d'application) | un clic, après confirmation du destinataire |

## 4. Données (ajouts à `jobs.db`, migration automatique, rien n'est supprimé)
```
candidatures(id, offer_id, version, lettre, mail, points_cv, questions, modele, prompt_version,
             cree_le, modifie_le, statut, envoyee_le, mode_envoi, destinataire, note)
  statut : brouillon -> validée -> envoyée -> réponse | sans suite | refusée
  une ligne par version ; modifier un texte validé crée une nouvelle version (l'ancienne reste)
journal(id, quand, offer_id, candidature_id, action, detail)    -- qui a fait quoi, quand
```
Le statut de l'offre (`postulée`) est posé automatiquement quand la candidature passe à `envoyée`.

## 5. Génération des brouillons (2b)
- Entrée : `data/cv.txt`, offre complète, `profil_recherche`, ton demandé (sobre, professionnel).
- Un appel Ollama **par partie** (lettre 150 à 250 mots, mail 4 à 6 lignes, points du CV à citer, 5 questions probables) : réponses courtes, validation du format, une nouvelle tentative, sinon la partie reste vide et marquée en erreur.
- Vitesse : environ 5 mots/s avec `qwen2.5:7b` sur processeur, soit 2 à 3 minutes par offre. Une file d'attente à un seul travail à la fois, jamais en parallèle du scoring ; les offres ≥ `preparation.seuil` (défaut 70) sont préparées automatiquement après le `run`, au plus `preparation.max_par_jour` (défaut 5). Le bouton « Préparer » sert pour les autres.
- Contrôles par le code avant d'afficher : longueur, présence du nom de l'entreprise et de l'intitulé, aucune adresse e-mail ni numéro inventé, absence de formules inachevées (`[Nom]`, `[Entreprise]`).
- Chaque brouillon conserve le modèle et la version du prompt (`PROMPT_VERSION` propre aux candidatures).

## 6. Page web (2a)
- `python -m jobagent web` écoute sur `0.0.0.0:8090` (service systemd `jobagent-web`, utilisateur `jobagent`).
- Pages : **À traiter** (offres ≥ seuil, nouvelles), **Toutes les offres** (filtres statut, score, source), **Fiche offre** (description, score et pourquoi, brouillon, boutons), **Candidatures** (par statut), **Système** (sources, dernières exécutions, état d'Ollama).
- Connexion par mot de passe (haché `scrypt`, stocké dans `.env`), cookie de session signé (`HttpOnly`, `SameSite=Strict`, durée 12 h), jeton anti-CSRF sur chaque action, blocage temporaire après échecs répétés. HTTPS assuré par le reverse-proxy.
- Aucune clé, aucun jeton n'est jamais affiché ; modification des clés **non** possible depuis la page.

## 7. Envoi par e-mail (2d, plus tard)
- SMTP sortant avec mot de passe d'application (variables `SMTP_*` dans `.env`), règle OPNsense dédiée (CT114 → serveur SMTP, port 587/465 seulement).
- Écran de confirmation obligatoire : destinataire, objet, texte final, pièces jointes ; un seul clic envoie ; l'envoi est journalisé (date, destinataire, empreinte du texte) ; pas de renvoi automatique.
- Hors périmètre : postuler par un formulaire de site tiers, envoi sans clic, relances automatiques.

## 8. Mise en réseau
Route `jobs.local` dans le reverse-proxy (CT105, certificat auto-signé comme les autres) vers `192.168.20.226:8090` ; réécriture DNS d'AdGuard ; règle OPNsense EXPOSE vers `192.168.20.226:8090` ; accès depuis CLIENTS déjà ouvert vers le reverse-proxy 80/443 ; moniteur Kuma ; la matrice de segmentation reçoit une ligne « Job-agent web ». Tailscale : ajouter `192.168.20.226` aux routes annoncées si l'accès à distance est voulu.

## 9. Tests et sécurité
- Tests automatiques sans réseau (fausses réponses Ollama et SMTP) : migration, cycle de statuts, versions, contrôles de brouillon, authentification (mauvais mot de passe, session expirée, CSRF), pages sans fuite de secret.
- Déploiement comme en phase 1 (ZIP de `main`, comparaison du nombre de tests).
- Sauvegarde : CT114 est déjà dans le `vzdump` du dimanche ; la base contient les candidatures.

## 10. Questions encore ouvertes
- Format de la lettre exportée (texte seul dans un premier temps ; PDF possible ensuite avec le CV joint).
- Faut-il aussi préparer une candidature pour les offres à la limite du seuil ?
- Boîte e-mail d'envoi (phase 2d) : à choisir à ce moment-là.
