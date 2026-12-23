# Chargement initial — première mesure du 9 novembre 2026

Diagnostic du point 2, en cours. Aucun changement de stockage ou de stratégie de
cache n’est approuvé par ce rapport. Référence applicative examinée : `d20214b`.
[Profilage serveur](https://github.com/Hicha-m/track-radio/actions/runs/42652257552).

## Protocole et limites

Le script `scripts/profile_loading.py` est exécuté par le workflow manuel
`loading-diagnostics.yml`, dans le conteneur API. Une connexion SQLite est mise
en lecture seule et les calculs sont bornés par un progress handler. Aucun cache
du processus API n’est vidé, aucun titre, résultat, paramètre SQL ou secret n’est
imprimé. Les services appliquent la blacklist et une liste personnelle vide :
ce relevé ne représente pas les préférences d’un navigateur particulier.

Le premier calcul du classement a un cache applicatif vide dans un processus
isolé. Le cache disque du système et celui du service existant ne sont pas
contrôlés. « À froid » ne signifie donc pas machine redémarrée. Les appels
HTTP locaux utilisent ensuite le vrai processus API ; leur premier état de cache
est inconnu. L’API, le worker et les quotas CPU continuent à fonctionner pendant
la mesure. Deux échantillons ne permettent pas de calculer un p95 représentatif.

`cursor_execute_ms` mesure les appels au pilote SQL ; la récupération des lignes,
la préparation des objets et la contention CPU peuvent aussi contribuer au temps
total. La différence ne doit pas être baptisée automatiquement « temps Python ».
SQLite utilise ici `EXPLAIN QUERY PLAN`, pas le `EXPLAIN ANALYZE` de PostgreSQL.

## Résultats

| Calcul direct dans le processus isolé | Total | Temps cumulé `cursor.execute` |
| --- | ---: | ---: |
| Classement, période de 7 jours, premier calcul | 701,76 ms | 558,69 ms |
| Même classement, mêmes paramètres | 6,42 ms | 0,12 ms |
| Classement, début de période décalé de 30 s | 381,72 ms | 373,87 ms |
| Titres courants, premier appel | 204,22 ms | 99,22 ms |
| Titres courants, répétition | 91,61 ms | 0,33 ms |
| Tableau admin, premier appel | 13 667,47 ms | 13 658,86 ms |
| Tableau admin, répétition | 16 431,67 ms | 16 013,92 ms |

| HTTP via loopback du serveur | Premier échantillon | Deuxième échantillon |
| --- | ---: | ---: |
| Classement | 2 884,07 ms | 16,49 ms |
| Titres courants | 3 879,63 ms | 143,01 ms |
| Image station 2, redirection suivie | 224,57 ms | 32,43 ms |
| Tableau admin authentifié | 11 902,76 ms | 13 023,36 ms |

Contrôle depuis le poste de travail, avec période du signalement : classement
HTTP 200 à 559,72 ms, titres courants HTTP 200 à 1 762,91 ms, redirection d’image
HTTP 307 à 115,18 ms sans téléchargement final. Ces relevés ont un autre réseau
et un autre contexte ; ils ne s’additionnent pas aux durées du tableau.

## Lecture des plans

- `SEARCH plays USING COVERING INDEX ix_plays_period_cover (detected_at>?)` :
  le classement utilise un index couvrant pour restreindre la période. Cela évite
  de lire les larges payloads des lignes complètes, mais pas de parcourir tous les
  passages de la période.
- `USE TEMP B-TREE FOR GROUP BY` et `ORDER BY` : SQLite construit des structures
  temporaires pour regrouper et classer. `LIMIT 20` borne les résultats renvoyés,
  pas nécessairement le travail d’agrégation préalable.
- `CORRELATED SCALAR SUBQUERY` puis recherche dans
  `ix_global_exclusions_match` : la blacklist est appliquée dans le calcul.
  La retirer pour gagner du temps serait un changement incorrect de résultat.
- Les titres courants utilisent l’index station/date pour retrouver les derniers
  passages, puis leurs clés primaires et l’index de catalogue. Ce relevé ne prouve
  pas un balayage complet de l’historique pour le cas observé.
- Le tableau admin fait quatre SELECT, dont deux `SCAN track_metadata`, avec
  vérification des exclusions. Le code compte séparément les fiches visibles et
  les fiches à revoir. La somme des temps SQL est très élevée, mais le relevé
  cumulé ne dit pas encore lequel des quatre SELECT en porte quelle part.

## Conclusion provisoire et options

Le signalement de lenteur répétée du tableau admin est reproduit. Le cache du
classement aide fortement sur une clé identique ; des timestamps différents
changent cette clé. Les 15 s initialement signalées pour le classement et l’image
ne sont pas reproduites à l’identique, et aucune cause unique ne doit leur être
attribuée sans nouvelle mesure.

Première proposition : détailler les temps de chaque SELECT et comparer une
agrégation commune des deux compteurs du catalogue aux deux calculs existants.
Elle peut éviter un parcours et une répétition du filtre, mais son gain reste à
mesurer. Un index couvrant adapté ou des champs normalisés persistés sont d’autres
options à évaluer si ce calcul reste trop coûteux ; ils impliquent stockage,
migration et maintenance. Un cache admin réduit les recalculs répétés, mais ne
corrige pas le coût à froid et introduit un délai d’affichage. PostgreSQL n’est
pas établi comme nécessaire par ces mesures.

Les objectifs proposés au product owner sont inférieurs à 2 s pour le tableau
admin et 1 s pour classement/titres côté serveur, sans nouveau cache par défaut.
Ce sont des propositions, pas des objectifs approuvés ni des gains annoncés.
Le choix, les mesures avant/après, les essais avec exclusions personnelles et
l’analyse du parcours navigateur restent à compléter avant de cocher le point 2.

## Arbitrage confirmé et correction retenue

Le product owner a confirmé l’objectif admin inférieur à 2 s, sans nouveau cache.
Le [profilage détaillé](https://github.com/Hicha-m/track-radio/actions/runs/42653679601)
compare les calculs dans un même instantané en lecture seule : les compteurs
sont identiques. Les deux comptages séparés du catalogue prennent environ
3 s et 11–12 s. L’agrégation unique seule reste à 12–13 s : elle ne suffit pas.

La correction préparée associe l’agrégation unique à un index couvrant SQLite
sur artiste, titre, statut de fiche, statut des paroles et identité. Le filtre
d’exclusion utilise toujours les mêmes colonnes et la même normalisation.
L’index évite de parcourir les lignes complètes contenant les payloads fournisseurs.
Il ajoute du stockage et un coût d’entretien lors des écritures ; sa création
nécessite une migration, couverte par la sauvegarde du déploiement. Aucun cache
admin ou changement de moteur n’est introduit. Le gain réel reste à vérifier
après installation de l’index ; aucun succès sur l’objectif de 2 s n’est encore annoncé.

Validation locale : 406 tests Python, 16 tests JavaScript, Ruff et configuration
validés. Migration aller/retour et utilisation de l’index couvrant vérifiées ;
compteur à zéro sur catalogue vide, absence de double comptage, mise à jour sans
cache, exclusions personnelles/globales et historique préservés. Parcours admin
1440/1024/390/320 px réussis sur base temporaire.

## Mesure après index (révision 43da6d8)

[Profilage après déploiement](https://github.com/Hicha-m/track-radio/actions/runs/42655232489) :
le tableau admin prend 797 puis 305 ms en appel direct et **180 puis 195 ms en HTTP**.
L’objectif admin inférieur à 2 s est atteint sur ces échantillons, sans nouveau
cache. Le plan utilise `SCAN track_metadata USING COVERING INDEX
ix_track_metadata_review_cover`. La comparaison des compteurs est toujours identique.
Les conditions du relevé restent celles précisées plus haut, sans liste personnelle.

Le premier appel HTTP au classement a cependant pris 12 033 ms (puis 53 ms),
contre 1 688 ms pour le calcul direct. Le point 2 reste donc ouvert : le gain
admin ne prouve pas une résolution générale du premier chargement. Un chronométrage
`Server-Timing` est ajouté uniquement sur demande explicite authentifiée par la
clé admin, pour trois routes JSON, afin de distinguer temps API, exécution SQL,
plus longue exécution et nombre de requêtes. Aucun SQL, paramètre, résultat ou
secret n’est exposé. Il n’est pas activé sur les redirections d’images et la clé
n’est jamais envoyée au fournisseur d’image.

## Attentes API et lecture du catalogue

Le [chronométrage authentifié](https://github.com/Hicha-m/track-radio/actions/runs/42656833907)
mesure un premier classement HTTP à 2 512 ms : préparation API 2 411 ms, dont
394 ms dans `cursor.execute`. Il confirme une attente hors de cette mesure SQL,
sans l’attribuer entièrement à un composant. Le tableau admin reste à 325–335 ms.

Un test contrôlé reproduit séparément le blocage d’un classement déjà en cache
par le SQL lent d’un autre classement : le verrou global restait tenu pendant
l’exécution. La correction limite ce verrou aux accès au cache. Les filtres,
clés, TTL et limite de 64 entrées restent identiques. Plusieurs calculs à froid
peuvent désormais s’exécuter simultanément, bornés par le pool SQL ; deux requêtes
identiques arrivant à froid peuvent recalculer le même résultat. Ce compromis
évite de bloquer tous les résultats chauds derrière un calcul indépendant.

La lecture publique du catalogue est aussi limitée aux champs effectivement
rendus. Elle ne charge plus candidats, paroles complètes, tentatives ou autres
payloads internes pour afficher un classement. La projection conserve exactement
la réponse publique, vérifiée par test. Cette réduction est indépendante de la
pochette de station et ne promet pas d’accélérer son fournisseur distant.

409 tests Python réussis, dont non-blocage d’un résultat chaud, égalité de la
réponse publique et absence de lecture des payloads internes. Les mesures après
ces deux dernières corrections restent à relever avant de conclure sur le
premier classement et le parcours navigateur.

## Recherche du précédent visible

[Relevé sur ec65b5a](https://github.com/Hicha-m/track-radio/actions/runs/42658379581) :
classement direct à cache applicatif vide 401 ms, cache chaud 1,75 ms ; HTTP
1 562 puis 6,78 ms. Admin HTTP 196 puis 226 ms. Image testée 84 puis 22 ms.
Ces mesures ponctuelles ne constituent pas un p95 ni une garantie sous toute charge.

Les titres courants présentent cette fois une requête supplémentaire et prennent
1,66–1,87 s directement, 2,45/1,60 s en HTTP. Le parcours de repli vers le précédent
visible utilisait `row_number()` sur tous les passages visibles des stations
concernées. Ce travail peut se produire lors de la récupération des lignes,
après le `cursor.execute` mesuré, qui reste ici de quelques millisecondes.

La dernière correction remplace ce classement de tout l’historique par une
sous-requête corrélée par station, triée par date puis identifiant décroissants,
avec `LIMIT 1`. Dates et exclusions sont appliquées dans cette sous-requête,
**avant** la limite. L’index station/date existant permet de chercher le premier
passage admissible plutôt que numéroter l’ensemble des passages. Aucun nouvel
index, cache ni changement de fraîcheur n’est ajouté pour ce parcours.

410 tests Python réussis. Un historique de plusieurs stations vérifie l’ordre,
les égalités de dates, les exclusions personnelles/globales, les passages futurs
et la conservation des lignes. Les parcours des cartes radio 1280/414/320 px
valident aussi états courant/ancien/masqué, pochettes, mises à jour et administration.
Le relevé après cette dernière modification et le statut terminal de livraison
restent à vérifier avant clôture du point 2.

## Lot 1 — isolation des requêtes (18 décembre 2026)

### Outil de mesure

`scripts/perf/generate.py` crée une base SQLite synthétique reproductible à partir
des vraies migrations et de la vraie configuration des radios (graine fixe, aucune
donnée de production). Par défaut : 26 radios, 120 jours, environ 1,1 million de
passages, 1,7 Go. `scripts/perf/run.py` démarre un processus API neuf avec les
options uvicorn du `Dockerfile`, prépare les classements, mesure une première
visite seule, puis des visiteurs qui rechargent l’accueil (HTML et appels API en
parallèle, comme le navigateur) pendant que des utilisateurs cherchent et que le
préparateur tourne. Il donne p50/p95/max par route et sort en échec au-delà des
seuils demandés. Le workflow manuel et hebdomadaire `performance.yml` l’exécute
avec un seuil de 200 ms au p95 pour chaque route de l’accueil et zéro erreur.

```bash
python scripts/perf/generate.py /tmp/perf.db
python scripts/perf/run.py /tmp/perf.db --visitors 10 --searchers 2 --seconds 90
```

### Causes reproduites

Avec 10 visiteurs et 2 utilisateurs de la recherche sur cette base, la version
`bc67b17` sert la page d’accueil complète en 5,0 s au p50 et **10,1 s au p95**,
avec 1 611 erreurs (`500` après 5 s d’attente de pool, `503` d’uvicorn) :

- deux connexions SQL pour toute l’API : une recherche de 25 à 55 s en occupait une ;
- `--limit-concurrency 24` alors qu’une page déclenche environ 14 requêtes ;
- la lecture du classement réappliquait la blacklist avec une fonction Python
  par ligne préparée, en concurrence pour le GIL avec les recherches ;
- la découverte des images de station téléchargeait les sites officiels pendant
  la requête, sous un verrou commun, avec un cache perdu à chaque redémarrage.

En production, la même révision a donné une première visite de 10,7 s (dont
10,3 s pour une image de station et une réponse `500`) et une recherche par
défaut interrompue après plus de 60 s.

### Corrections

- Pools séparés interactif / lourd, budget SQL par requête, `503` + `Retry-After`
  en cas de dépassement ou de saturation (voir `ARCHITECTURE.md`).
- `--limit-concurrency 256` ; API à 512 Mo et 1 CPU par défaut en production
  (`API_MEMORY_LIMIT`, `API_CPUS`), le cache disque de la base comptant dans la
  limite mémoire ; `mmap_size` 256 Mio, cache 4 Mio par connexion.
- Classement préparé : seules les exclusions personnelles sont évaluées à la
  lecture ; la blacklist est appliquée à la préparation et la révision vérifiée.
- Images de station découvertes par le worker et enregistrées (`0019`).
- Quota de connexion admin et limite de débit des routes coûteuses
  (`HEAVY_REQUESTS_PER_MINUTE`, 120 par défaut) par adresse du visiteur
  (`CLIENT_IP_HEADER=cf-connecting-ip` derrière le tunnel).
- Une fiche catalogue incomplète ne fait plus échouer tout un classement.

### Mesure après correction

Mêmes conditions (10 visiteurs, 2 chercheurs, 90 s, préparateur actif) :

| Route | p95 avant | p95 après |
| --- | ---: | ---: |
| `/` (HTML) | 5 009 ms | 59 ms |
| `/api/stats/prepared` | 1 149 ms | 116 ms |
| `/api/stations/now-playing` | 5 032 ms | 132 ms |
| `/api/exclusions/revision` | 5 034 ms | 66 ms |
| `/api/stations/N/artwork` | 5 041 ms | 72 ms |
| Page d’accueil complète | 10 064 ms | 173 ms |
| Erreurs | 1 611 | 14 (recherches interrompues) |

La recherche regroupée sur tout l’historique dépasse toujours son budget de
10 s et répond `503` au lieu de bloquer le site : elle relève du lot 4 (table des
morceaux et index plein texte), comme les exclusions sans fonction Python
(lot 2). Ces chiffres viennent d’une machine de développement à 4 cœurs ; la
production a moins de CPU et un autre disque, ils ne constituent pas un p95
de production.

### Lot 3 : préparateur de classements par différence

Avant, le préparateur recalculait les quatre périodes toutes les 30 s, réécrivait
une génération complète puis supprimait la précédente. Sur la base de mesure
(1,1 million de passages), chaque cycle produisait environ 440 000 lignes,
durait 12 à 17 s de CPU et écrivait environ 500 Mo sur disque, soit plus d’un
cœur à moitié occupé et environ 1 Go écrit par minute.

Désormais (migration 0020), chaque période suit sa cadence : 30 s pour 24 h,
2 min pour 7 jours, 10 min pour 30 jours et tout l’historique, et toutes après un
changement de blacklist. Seuls les comptes modifiés sont écrits.

| Période | Durée d’une actualisation | Écrit durablement |
| --- | ---: | ---: |
| 24 h | 0,06 s | ≈ 0,2 Mo |
| 7 jours | 0,33 s | ≈ 0,2 Mo |
| 30 jours | 1,2 s | ≈ 0,2 Mo |
| Tout l’historique | 4,0 s | ≈ 0,2 Mo |

Le CPU moyen du préparateur passe d’environ 50 % d’un cœur à environ 1,5 %, et
les écritures d’environ 1 Go/min à moins de 1 Mo/min. Sur la machine de mesure
(4 cœurs, disque local rapide), la latence de l’accueil ne change pas au-delà de
la variance (page complète au p95 : 124 à 174 ms contre 139 ms, sans chercheurs),
car le préparateur y tourne sur un autre cœur. Le gain attendu concerne le
serveur de production, au disque plus lent, où des pics réguliers suivaient le
cycle de 30 s ; il reste à vérifier sur place.


## Dégradation signalée le 20 décembre 2026

### Constat

- Les déploiements de `6a5a10a` et `94dc2e2` ont échoué : la copie de la base
  aboutissait (≈ 3 min 20 s), puis `PRAGMA quick_check` dépassait à lui seul la
  limite de 15 minutes. Rien n’était déployé et la production restait sur
  `9d40801`, dont le préparateur reconstruit les quatre périodes toutes les 30 s.
- Le serveur était saturé : téléchargement des images passé de 30 s à 11 min,
  classement 7 jours brut interrompu après plus de 20 s, `now-playing` à 6,3 s au
  premier appel (104 ms de SQL), 204 ms ensuite.
- Chaque modification de la blacklist rendait le classement préparé indisponible
  (`503`, « Classement indisponible ») jusqu’à la republication suivante.

### Mesure du préparateur

Base de mesure (1,1 million de passages, 1,7 Go), processus seul :

| Version | Durée | CPU | Écrit sur disque |
| --- | ---: | ---: | ---: |
| `9d40801` (production) | 2 min | 88 s | 3 044 Mo |
| `6a5a10a` (cadences 30 s / 2 / 10 / 10 min) | 10 min | 13 s | 756 Mo |
| Cadences 1 / 5 / 15 / 30 min | 10 min | 6 s | 422 Mo |

Rapporté à 10 minutes, l’ancien préparateur demandait ≈ 0,7 cœur et ≈ 15 Go
d’écriture, alors que le worker de production dispose de 0,5 CPU : il saturait
le CPU et le disque du serveur, et donc l’API et les déploiements.

### Corrections

- Contrôle de la sauvegarde borné à 7 minutes ; au-delà, l’instantané n’est
  accepté que si sa taille correspond à ses pages et si chaque table et index
  s’ouvre. Durée maximale du job de déploiement portée à 60 minutes ; le journal
  indique la capacité du serveur et la taille de la base avant la sauvegarde.
- Cadences du préparateur : 1 min (24 h), 5 min (7 jours), 15 min (30 jours),
  30 min (tout l’historique), et toujours aussitôt après un changement de
  blacklist.
- Après un changement de blacklist, la lecture applique les exclusions globales
  en attendant la republication au lieu de répondre `503` (`pending`).
- Un résultat lu est gardé en mémoire jusqu’à la publication suivante : les
  rechargements suivants ne relisent pas les comptes.
- L’accueil embarque le classement préparé de sa vue ; le navigateur l’affiche
  sans attendre l’API, conserve le classement affiché en cas d’échec et réessaie
  automatiquement (1 s à 30 s, `Retry-After` respecté).


## Mesure du préparateur en conditions de production et phase 2 (21 décembre 2026)

### Ce que la production montrait après le déploiement de `5a96ff0`

Mesures publiques et observation `Capacity observation` (15 min, agrégats seuls) :

- accueil `/?days=7` : 27 s avant le premier octet ; `/api/version`, qui ne lit pas
  la base, ne répondait pas en 60 s ; puis une minute de `502` (API redémarrée) ;
- serveur : 2 vCPU d’une instance Oracle Micro (environ 1/8 de cœur garanti),
  951 Mio de mémoire, charge 13,9 au déploiement, ≈ 480 Mio de swap utilisés ;
  l’API n’avait que 16 à 30 Mio résidents : le reste était en swap ;
- collecteur `unhealthy` pendant toute l’observation (battement de cœur âgé de 14
  à 27 min) : plus aucun cycle de collecte ne se terminait ; c’est aussi ce qui a
  fait échouer le contrôle « Collection diagnostics » du déploiement.

### Le préparateur sous les limites du conteneur

La mesure précédente avait été faite sans limite de mémoire : la base tenait dans
le cache et le coût disque n’apparaissait pas. Le préparateur tourne pourtant dans
le conteneur du collecteur, limité à 128 Mio cache disque compris. Base de mesure
synthétique (1,1 million de passages, 1,7 Go), 50 % d’un cœur, 128 Mio, cache
disque vidé avant chaque mesure :

| Actualisation (`5a96ff0`) | Durée | Lu | Écrit |
| --- | ---: | ---: | ---: |
| 24 h (chaque minute) | 8,6 s | 359 Mo | 181 Mo |
| 7 jours (toutes les 5 min) | 14,4 s | 443 Mo | 223 Mo |
| 30 jours (toutes les 15 min) | 50,4 s | 931 Mo | 327 Mo |
| Tout l’historique (toutes les 30 min) | 152 s | 1 848 Mo | 708 Mo |

Soit environ 17 Go lus et 7 Go écrits par demi-heure, en continu, sur le disque
d’une machine qui ne garde que quelques centaines de Mio en cache. La table
`play_counts` y contribuait : 555 Mo (un tiers de la base) pour 1,08 million de
lignes, presque autant que de passages.

Deux causes aggravantes, mesurées :

- `mmap_size` de 256 Mio dans un conteneur de 128 Mio : une lecture complète de
  l’historique lit 16 Go avec la projection, 4,4 Go sans ;
- `Session.execute` de l’ORM met toutes les lignes en mémoire avant la première
  (187 Mio pour 30 jours de passages) : la préparation était tuée par la limite.

### Corrections

- Migration 0021 : journal `ranking_changes` tenu par triggers, position
  `change_id` par période, suppression de `play_counts`.
- Préparateur incrémental : chaque minute, toutes périodes, journal puis
  passages entrant et sortant de la fenêtre, en une transaction courte.
- Recomptage complet (premier usage, blacklist, longue interruption) en flux,
  par index couvrant, mémoire bornée, une période par passage, lots espacés.
- Production : `SQLITE_MMAP_BYTES=0` pour les workers, priorité CPU à l’API
  (`cpu_shares` 1024 / 256 / 64), découverte de médias toutes les 90 s au lieu
  de 30 s, puis 60 s pour rester sous le contrôle de 180 s du déploiement (`DISCOVERY_INTERVAL_SECONDS`).

### Mesure après correction

Mêmes conditions (50 % d’un cœur, 128 Mio, cache vidé) :

| Actualisation incrémentale | Durée | Lu | Écrit |
| --- | ---: | ---: | ---: |
| 24 h | 0,1 à 0,2 s | 0,5 à 4,7 Mo | 0,2 à 0,7 Mo |
| 7 jours | 0,06 à 0,18 s | 0,3 à 1,1 Mo | 0,1 à 4,6 Mo |
| 30 jours | 0,05 à 0,06 s | 0,5 Mo | 0,2 Mo |
| Tout l’historique | 0,01 s | 0 | 0 |

| Recomptage complet (rare) | Durée | Lu | Écrit | Mémoire max |
| --- | ---: | ---: | ---: | ---: |
| 24 h | 3,6 s | 98 Mo | 17 Mo | 78 Mio |
| 7 jours | 7,4 s | 128 Mo | 91 Mo | 85 Mio |
| 30 jours | 30 s | 325 Mo | 262 Mo | 86 Mio |
| Tout l’historique | 115 s | 2 253 Mo | 2 333 Mo | 84 Mio |

La migration 0021 dure 31 s sur la base de mesure (1 cœur, 512 Mio) et libère
142 540 pages (557 Mo), réutilisées par les écritures suivantes ; le fichier ne
rétrécit pas sans `VACUUM`. Au premier démarrage, chaque période est recomptée
une fois. Le recomptage de tout l’historique reste coûteux : il ne survient
qu’au déploiement de cette migration et après un changement de blacklist.

Les durées viennent d’une machine de développement bridée par cgroup ; le
processeur et le disque de production sont plus lents : ces chiffres restent à
confirmer sur le serveur après déploiement.


### Après déploiement : ce que la production a encore montré

- La migration 0021 a dépassé l’attente de 420 s du déploiement : Compose a
  laissé le collecteur et la découverte arrêtés. `deploy.sh` attend désormais
  que l’API devienne saine puis relance les services.
- Avec les workers arrêtés, l’accueil répondait en 0,05 à 0,35 s (27 s avant).
- Le recomptage initial des vues 30 jours et tout l’historique a duré plus de
  25 minutes en production (30 s sur la machine de mesure bridée), interrompu à
  chaque déploiement ; leurs lectures dépassaient le budget SQL (503). Les vues
  publiées avant le journal repartent désormais du début du journal, sans
  recomptage, et une lecture interrompue sert la dernière vue calculée.
- Le battement de cœur du collecteur vieillissait sans fin, avant comme après :
  dans le même processus, l’enrichissement (sélection avec fonction Python de
  blacklist, écritures en attente du verrou) et la recherche YouTube tournaient
  sur la boucle d’événements qui collecte les radios, et les priorités
  d’enrichissement recomptaient chaque minute une semaine de passages (13 à 26 s
  mesurées en production). Ces accès passent dans des threads et les priorités
  lisent le classement préparé.
- Les routes publiques d’extrait et de vidéo faisaient de même dans l’API : une
  écriture en attente du verrou y figeait toutes les requêtes.

### Changement de blacklist sans recomptage

Même base de mesure, 50 % d’un cœur, 128 Mio, cache vidé ; titre le plus diffusé
(67 000 passages) :

| Opération | Avant (recomptage des 4 périodes) | Après | Verrou d’écriture |
| --- | ---: | ---: | ---: |
| Masquer | ≈ 3 min, 2,9 Go lus, 2,7 Go écrits | 1,3 s, 13 Mo lus | < 0,5 s |
| Rétablir | idem | 7 s, 260 Mo lus | < 0,5 s |

### Production après les correctifs de la boucle et du journal (21 décembre, 04:30)

Diagnostic `Preparer diagnostics` (agrégats seuls) : les quatre vues âgées de 60 s,
positionnées dans le journal, blacklist enregistrée, aucune ligne orpheline,
aucun recomptage ; charge du serveur 2,9 (8 à 14 avant). Échantillon public de
4 minutes : accueil p50 0,85 s, p95 2,4 s, sans erreur (27 s avant). Restait un
défaut : la première lecture d’une vue après chaque publication dépassait le
budget SQL interactif de 2 s (503). Elle utilise désormais le budget lourd (10 s),
l’accueil embarque le dernier classement servi sans relecture, et les vues
longues sont publiées moins souvent (2, 10 et 30 min pour 7 j, 30 j et tout).

Le déploiement suivant a échoué sur la vérification YouTube (`OperationalError`) :
une passe du préparateur (11 à 23 s en production, conteneur du collecteur à 100 %
de son quota) se faisait presque entièrement sous le verrou d’écriture, pris dès
le début ; les autres écritures, qui attendent au plus 5 s, échouaient. La passe
lit désormais tout dans un instantané sans verrou, puis n’ajoute sous le verrou
que les entrées journalisées entre-temps avant d’écrire (test : aucune lecture de
`plays` sous le verrou, passage inséré entre les deux phases bien compté).

### Production après 721bc29 (21 décembre, 06:15)

Déploiement « healthy » : recherche YouTube, collecte, observation de la collecte
et découverte de médias vérifiées. Diagnostic : vues 24 h et 7 j à jour, 30 j
(383 s) et tout l’historique (1 062 s) dans leur cadence, blacklist enregistrée,
aucun recomptage ni ligne orpheline. Échantillon public de 8 minutes (37 passages
sur 5 adresses, 185 requêtes, aucune erreur) :

| Adresse | p50 | p95 | max |
| --- | ---: | ---: | ---: |
| `/?days=7` | 499 ms | 1 999 ms | 10 669 ms |
| `/api/stats/prepared?period=7` | 404 ms | 2 802 ms | 6 746 ms |
| `/api/stations/now-playing` | 501 ms | 2 404 ms | 4 753 ms |
| `/api/exclusions/revision` | 104 ms | 624 ms | 1 920 ms |
| `/api/version` | 100 ms | 296 ms | 688 ms |

Au départ : accueil à 27 s, `/api/version` sans réponse en 60 s, classements 30 j
et tout l’historique en `503`, collecteur arrêté de fait.

Limites restantes, hors du code de ce lot :

- le serveur (1/8 de cœur garanti, 951 Mio partagés avec d’autres services, swap
  utilisé) reste la contrainte : une passe du préparateur y dure 20 à 140 s et le
  conteneur du collecteur atteint son quota CPU ; les vues restent dans leur
  cadence, mais l’API, en partie en swap, a des pointes de plusieurs secondes ;
- chaque déploiement dure environ 45 minutes, dont une vingtaine pendant
  lesquelles la sauvegarde complète de la base (copie puis contrôle d’intégrité
  borné à 7 minutes) sature le disque et rend le site lent ou indisponible.

### Redémarrages des workers (22 décembre)

Diagnostic de production sur `0e1b9ca`, 15 h après son déploiement : 7 redémarrages
du collecteur et 2 de la découverte, sans arrêt mémoire. Toutes les traces se
terminent dans `supervision.report` sur `database is locked`. Un worker dont une
écriture échouait notait son erreur dans la même base verrouillée ; cette seconde
erreur, non rattrapée, arrêtait tout le processus, collecte et préparateur compris.
Le point de santé étant touché au démarrage, le conteneur paraissait sain.

- L’état des workers est enregistré au mieux : un échec est journalisé, jamais
  propagé. La reprise du calendrier au démarrage est réessayée dans la boucle
  (`tests/test_worker.py`, tests qui échouent sans le correctif).
- Les vérifications de déploiement attendent la fin du redémarrage : recherche
  YouTube réessayée sur base verrouillée (2 min au plus), première collecte
  attendue 5 min au lieu de 42 s. Un échec durable reste un échec.
- Les routes d’administration du catalogue n’exécutent plus de SQL sur la boucle
  d’événements ; la liste d’exceptions du test de budget est vide.
- Le workflow `Preparer diagnostics` donne le nombre de redémarrages et leur cause.

Ce qui tient le verrou plus de 5 s n’est pas établi : le disque est lent et
plusieurs processus écrivent.

### Mémoire de l’API en endurance (22 décembre)

La mémoire anonyme montait tant que durait la charge (66 à 348 Mio en 24 min sous
limites, encore +45 Mio sur la seconde moitié). Aucun objet Python ne
s’accumulait : c’est la fragmentation des arènes de glibc, multipliées par les
threads. Comparaison sur 400 s à 15 visiteurs, mêmes requêtes (≈ 30 500) :

| Variante | Fin | Hausse en seconde moitié | p95 de la page, dernier quart |
| --- | ---: | ---: | ---: |
| Référence | 239 Mio | +24 Mio | 647 ms |
| Sans préparateur | 219 Mio | +21 Mio | 687 ms |
| Sans pochettes | 236 Mio | +31 Mio | 322 ms |
| `MALLOC_ARENA_MAX=2` | 118 Mio | +0,1 Mio | 596 ms |

L’image fixe donc `MALLOC_ARENA_MAX=2` ; les profils de charge reprennent la valeur
du `Dockerfile`.

Endurance de 24 min refaite avec ce réglage : 113 Mio, stables sur toute la seconde
moitié (+0,3 Mio), p95 de la page inchangé.

## Base allégée (22 décembre 2026)

### Mesures de production

| Mesure | Valeur |
| --- | --- |
| CPU retiré par l’hébergeur (*steal*) | 79 % sur 20 à 60 s ; 34 % depuis le démarrage |
| Mémoire | 951 Mio, ≈ 500 Mio en swap ; attente mémoire 14 à 45 % du temps |
| Disque | 95 % plein : 16 copies de déploiement de 1,4 Gio |
| Lectures du collecteur | 23 Gio en 4 h 40, pour une base de 1,4 Gio |
| Passages / fiches | ≈ 383 000 / ≈ 22 200 |
| Taille d’une fiche | ≈ 27 Kio, dont 26 Kio de propositions rarement lues |

Le collecteur cherchait les fiches à enrichir toutes les 20 s sans index utile, et
les colonnes testées se trouvaient après ces 26 Kio : SQLite devait les traverser.
La base synthétique, aux fiches légères, ne pouvait pas le montrer.

### Changements (migration 0023)

- `track_metadata` : état et affichage en tête de ligne, propositions en fin,
  compressées (zlib, sans perte) et chargées seulement à la demande ; index partiel
  des fiches en attente.
- `track_totals` : totaux par titre et radio, tenus par déclencheurs. La recherche de
  titres sans filtre de date ne regroupe plus tout l’historique. Elle utilise toujours
  les totaux du moment : `snapshot_id` ne s’y applique pas entre deux pages.
- Premiers titres de chaque classement enregistrés à la publication.
- Index `ix_plays_track_id` et `ix_plays_title` retirés (redondant, inutilisé).
- Déploiement : trois copies de la base gardées, refus si l’espace manque.

| Base de 1,12 million de passages, poste de développement | Avant | Après |
| --- | ---: | ---: |
| Fiches à enrichir (toutes les 20 s), lu | 49 Mio | 0,1 Mio |
| Rattrapage du catalogue (toutes les 20 s), lu | 5,2 Mio | 0,4 Mio |
| Recherche par défaut | 5,7 s | 0,6 s |
| Recherche par texte | 5,5 s | 0,6 s |
| Classement 7 jours, première lecture | 13 ms | 1,2 ms |
| Recherches en erreur sous charge | 16 sur 16 | 0 sur 36 |

Les résultats de recherche avant et après sont identiques. Ces durées ne valent pas
pour la production, qu’il faut mesurer après déploiement. La base garde sa taille sur
le disque tant qu’un `VACUUM` n’est pas fait ; l’espace libéré est réutilisé.

## Cent visiteurs simultanés (23 décembre 2026)

Mini PC, base synthétique de 30 jours (≈ 281 000 passages), API limitée à la moitié
d’un cœur et 512 Mio. Page = accueil complet, avec ses appels et ses pochettes.

| 100 visiteurs | Erreurs | Page p50 | Page p95 |
| --- | ---: | ---: | ---: |
| Avant, même page | 25,3 % | 6,2 s | 8,2 s |
| Après, même page | 0 % | 34 ms | 175 ms |
| Après, même page, 15 min | 0 % | 29 ms | 158 ms |
| Après, tous des filtres différents | 0,01 % | 0,7 s | 2,7 s |

- Paliers : objectif (p95 < 2 s, erreurs < 1 %) tenu à 100, dépassé à 150 (p95 3,0 s).
- Pic soudain à 300 : 5 % de refus contrôlés (`503`), retour à la normale ensuite.
- Mémoire : 109 Mio au plus en endurance, 189 Mio avec les filtres tous différents.
- Trente recherches lancées ensemble : environ un tiers refusées après 8 s d’attente ;
  `/health` répond en 0,1 s (6,1 s avant leur mise en file).

« Filtres différents » (`--varied`) est volontairement extrême : période, radios et
titres masqués propres à chaque visite. L’objectif de 2 s n’y est pas tenu.

### Causes et changements

- Chaque visiteur recalculait tout : les réponses publiques identiques sont calculées
  une fois et partagées brièvement (`app/visitor_cache.py`), vidées à chaque écriture.
- Les longues lectures SQLite se gênent entre fils (6 ms de CPU seule, 46 ms à douze) :
  elles passent chacune leur tour (`app/services/turns.py`).
- Les recherches attendent sans occuper de fil ; 12 requêtes traitées à la fois.
- Une liste commune par période sert aux sélections de radios et aux titres masqués.

Ces mesures ne valent pas pour la production, dont le processeur garanti est plus
faible (≈ 1/8 de cœur) : à mesurer après déploiement.

```bash
python scripts/perf/profiles.py copie.db --profile load --visitors 100 [--varied]
```

### Parcours réaliste à la vitesse de la production

`--journey` (`scripts/perf/journey.py`) simule des visites de deux minutes : accueil,
lecture, clics (radios, période ou recherche), ouverture d’un morceau, page laissée
ouverte et rafraîchie toutes les 30 s. Le 23 décembre 2026, un même calcul prenait
≈ 33 fois plus de temps sur micro1 que sur le mini PC : l’API y est donc limitée ici à
3 % d’un cœur. Base de 40 jours (≈ 374 000 passages), 100 visiteurs, 15 ms de réseau.

| API limitée à | Version | Erreurs | Accueil p50 / p95 | Titre ouvert p50 | Recherche p50 |
| --- | --- | ---: | ---: | ---: | ---: |
| 3 % | avant | 12,5 % | 89 / 139 s | 3,8 s | 15 s |
| 3 % | après | 2,8 % | 0,3 / 2,6 s | 2,9 s | 16 s |
| 6 % | après | 2,0 % | 0,1 / 0,5 s | 0,2 s | 10 s |
| 12 % | avant | 5,4 % | 0,4 / 7,2 s | 0,4 s | 5 s |
| 12 % | après | 0,7 % | 0,05 / 0,2 s | 0,07 s | 8 s |
| 25 % | après | 0,3 % | 0,05 / 0,2 s | 0,04 s | 7 s |

Limites : la recherche relit tous les titres (0,3 à 0,4 s de CPU) et reste lente ;
la mémoire de l’API en swap sur micro1 n’est pas reproduite.
