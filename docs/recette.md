# Recette (UAT) — validation par le product owner

La recette est la validation finale, par vous, avant de considérer une version
comme acceptée. Les critères du [PRD](../PRD.md) sont déjà vérifiés automatiquement
(`pytest -m acceptance`, `tests/acceptance/`) ; cette liste couvre ce qu'un test
ne peut pas juger : l'expérience réelle, sur le vrai site, avec un vrai navigateur
et un vrai téléphone.

Pour chaque ligne : cochez **OK**, ou notez ce que vous avez vu. Une ligne « KO »
bloque l'acceptation ; signalez-la avec l'heure, l'appareil et une capture.

Version recettée : `curl -s https://radio.hicham.dpdns.org/api/version` →
révision : ______  Date : ______  Appareils : ______

## 1. Premier accès (visiteur, sans cache)

| # | Action | Résultat attendu | OK / KO |
| --- | --- | --- | --- |
| 1.1 | Ouvrir l'accueil en navigation privée, sur téléphone (4G) | Page et classement visibles en moins de 3 s, sans « Classement indisponible » | |
| 1.2 | Idem sur ordinateur | Classement, radios et lecteur utilisables en moins de 2 s (décision D02) | |
| 1.3 | Lire la date du classement | Date affichée, retard d'une minute au plus (D03) | |
| 1.4 | Changer de période : 24 h, 30 jours, tout l'historique | Chaque vue s'affiche, sans message d'erreur | |
| 1.5 | Choisir une radio puis plusieurs | Le classement change ; les comptes semblent cohérents avec la sélection (F01) | |

## 2. Écoute

| # | Action | Résultat attendu | OK / KO |
| --- | --- | --- | --- |
| 2.1 | Lancer une radio | Le son démarre ; le titre en cours s'affiche, ou « dernier titre connu » clairement indiqué (règle 5) | |
| 2.2 | Lancer un extrait pendant la radio | La radio se met en sourdine ; jamais deux sons simultanés (F05) | |
| 2.3 | Naviguer vers Radios puis Recherche | La lecture continue sans rechargement (F02, F05) | |
| 2.4 | Couper le réseau 20 s pendant l'écoute | Trois réessais au plus, puis une action manuelle ; pas de boucle (F06) | |

## 3. Recherche et fiche

| # | Action | Résultat attendu | OK / KO |
| --- | --- | --- | --- |
| 3.1 | Rechercher un artiste connu | Résultats pertinents en quelques secondes ; pagination cohérente (F03) | |
| 3.2 | Ouvrir une fiche depuis le classement | Période et radios conservées ; information incertaine non présentée comme confirmée (F04) | |
| 3.3 | Masquer un titre (préférence personnelle) | Il disparaît du classement, des recherches et des exports (F08, F09) | |

## 4. Administration

| # | Action | Résultat attendu | OK / KO |
| --- | --- | --- | --- |
| 4.1 | Se connecter avec la clé | Accès au tableau de bord ; mauvaise clé refusée, essais limités | |
| 4.2 | Masquer globalement un titre du classement | Il disparaît pour tous les visiteurs dans la minute, sans « Classement indisponible » | |
| 4.3 | Le rétablir | Il réapparaît avec ses comptes d'origine dans la minute | |
| 4.4 | Supervision | Collecteur actif, tentatives récentes, quota YouTube visible (F11) | |
| 4.5 | Se déconnecter | Les pages d'administration redemandent la clé | |

## 5. Tenue dans le temps

| # | Vérification | Résultat attendu | OK / KO |
| --- | --- | --- | --- |
| 5.1 | Onglet *Actions* du dépôt, workflow **Monitoring** | Exécutions horaires vertes depuis la dernière mise en ligne | |
| 5.2 | Workflow **CD**, job *smoke* du dernier déploiement | Vert | |
| 5.3 | Revenir sur le site le lendemain | Classement à jour, titres en cours présents | |

## Décision

- [ ] Acceptée
- [ ] Refusée — lignes KO : ______

Signature / date : ______
