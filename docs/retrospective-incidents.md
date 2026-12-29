# Rétrospective des incidents

Du 11 octobre au 29 décembre 2026. Ce document reprend les pannes et les bugs de Track
Radio, un par un : d’où ils viennent, comment ils ont empiré, comment on les a résolus,
comment on aurait pu les éviter et ce qu’il faut en retenir. Il ne cherche pas de
coupable : plusieurs choix étaient bons le jour où ils ont été faits.

**Sources.** L’historique des commits, le code de chaque version, les journaux de
déploiement GitHub et les mesures de [performance-loading.md](performance-loading.md).
Quand la cause n’est pas prouvée, c’est écrit. Les heures des déploiements sont en UTC.

**Sommaire**

1. [L’essentiel](#1-lessentiel)
2. [Chronologie](#2-chronologie)
3. [L’incident principal : la latence](#3-lincident-principal--la-latence)
4. [Les déploiements bloqués](#4-les-déploiements-bloqués)
5. [Les pannes de collecte](#5-les-pannes-de-collecte)
6. [Les données fausses](#6-les-données-fausses)
7. [Les autres bugs](#7-les-autres-bugs)
8. [Ce que ces incidents ont en commun](#8-ce-que-ces-incidents-ont-en-commun)
9. [Ce qui reste à faire](#9-ce-qui-reste-à-faire)

## 1. L’essentiel

Le 20 décembre, l’accueil mettait **27 secondes** à répondre et la collecte des radios
était arrêtée de fait. Il n’y a pas eu une seule cause, mais une chaîne :

1. **La base recopiait tout.** Depuis le premier jour, chaque passage à la radio réécrit
   l’artiste et le titre en entier. Sans gravité avec peu de passages, ce choix rend tout
   plus lent à mesure que l’historique grandit.
2. **Le remède est devenu le problème.** Le 10 novembre, pour accélérer l’accueil, un
   programme s’est mis à recalculer tous les classements toutes les 30 secondes. Il a fini
   par occuper le processeur et le disque du serveur en permanence.
3. **On ne pouvait plus corriger.** Du 14 novembre au 18 décembre, aucune nouvelle version
   n’a pu être installée : la sauvegarde faite avant chaque mise à jour ne se terminait pas.
4. **Personne n’était prévenu.** Aucun contrôle régulier du site en ligne
   n’existait avant le 21 décembre.

| | Au pire (18 au 20 décembre) | Aujourd’hui (29 décembre) |
| --- | ---: | ---: |
| Accueil | 27 s | 0,2 à 0,4 s |
| `/api/version`, qui ne lit pas la base | pas de réponse en 60 s | 0,2 à 0,4 s |
| Recherche d’un titre | coupée après plus de 60 s | 0,3 à 0,5 s |
| Collecte | plus aucun tour terminé | active, aucun redémarrage en 32 h |

Mesures du 29 décembre : six essais par page, un seul visiteur, réseau compris. Elles ne
disent rien du comportement avec cent visiteurs.

**Le fond n’est pas encore corrigé.** Le site est rapide grâce à des calculs allégés et à un
serveur plus puissant, mais les titres sont toujours recopiés à chaque passage. La refonte
qui corrige cela existe sur la branche
[`refonte/base-relationnelle`](https://github.com/Hicha-m/track-radio/tree/refonte/base-relationnelle/docs/refonte)
et n’est pas en ligne.

## 2. Chronologie

| Date | Événement |
| --- | --- |
| 11 oct. | Premier code, sur PostgreSQL. Artiste, titre et texte brut dans chaque passage ([`492dccd`](https://github.com/Hicha-m/track-radio/commit/492dccd)) |
| 18 oct. | Passage à SQLite : 2 connexions, 24 requêtes à la fois, API à 160 Mo ([`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b), [`a0bdb48`](https://github.com/Hicha-m/track-radio/commit/a0bdb48)) |
| 19 oct. | L’enrichissement des titres démarre dans le même processus que la collecte ([`a93dc57`](https://github.com/Hicha-m/track-radio/commit/a93dc57)) |
| 6 nov. | Trois index accélèrent les classements, en recopiant encore les textes ([`0b4567f`](https://github.com/Hicha-m/track-radio/commit/0b4567f)) |
| 9 nov. | Première lenteur mesurée : 13 s pour le tableau d’administration, 2,9 s pour le classement ([`87dfafb`](https://github.com/Hicha-m/track-radio/commit/87dfafb)) |
| 10 nov. | Classements recalculés toutes les 30 s ([`f81b15f`](https://github.com/Hicha-m/track-radio/commit/f81b15f)) |
| 12 nov. | Dernière mise à jour réussie avant cinq semaines ([`a508d87`](https://github.com/Hicha-m/track-radio/commit/a508d87)) |
| 14 nov. | Trois mises à jour échouent pendant la sauvegarde |
| 18 déc. | Sauvegarde réparée ([`bc67b17`](https://github.com/Hicha-m/track-radio/commit/bc67b17)), requêtes lentes isolées ([`191ddf4`](https://github.com/Hicha-m/track-radio/commit/191ddf4)) |
| 19 déc. | Deux mises à jour échouent : le contrôle de la sauvegarde dépasse 15 min |
| 20 déc. | Accueil à 27 s, collecte arrêtée de fait. Le même jour, la page des titres d’Europe 2 et RFM se fige |
| 21 déc. | Huit versions installées dans la nuit. Accueil à 0,5 s en médiane au petit matin ([`721bc29`](https://github.com/Hicha-m/track-radio/commit/721bc29)), puis création de la suite de tests |
| 22 déc. | Redémarrages des workers, mémoire qui monte et disque plein à 95 %, corrigés |
| 23 et 24 déc. | Base allégée ; Europe 2 et RFM réparées ([`d238914`](https://github.com/Hicha-m/track-radio/commit/d238914), [`f5601af`](https://github.com/Hicha-m/track-radio/commit/f5601af)) |
| 28 déc. | Passage du serveur `micro1` au serveur `arm`, historique nettoyé ([`5e6d1e8`](https://github.com/Hicha-m/track-radio/commit/5e6d1e8), [`9954bfc`](https://github.com/Hicha-m/track-radio/commit/9954bfc)) |

## 3. L’incident principal : la latence

### 3.1 La cause de fond : le même texte recopié partout

- **Origine.** La table `plays` du premier commit ([`492dccd`](https://github.com/Hicha-m/track-radio/commit/492dccd)) contient `artist`, `title` et
  `raw_metadata` (le texte brut de la radio). Une chanson jouée 5 000 fois est écrite
  5 000 fois. Pour un prototype, c’était le plus simple, et ce n’était pas un problème.
- **Aggravation.** Chaque accélération a recopié les textes une fois de plus : identité de
  64 caractères par passage ([`86d1b25`](https://github.com/Hicha-m/track-radio/commit/86d1b25)), index contenant artiste et titre ([`0b4567f`](https://github.com/Hicha-m/track-radio/commit/0b4567f)), puis
  tables de classements préparés ([`f81b15f`](https://github.com/Hicha-m/track-radio/commit/f81b15f)). Le 23 décembre, la base pesait 1 427 Mio pour
  389 758 passages. Bien rangés, et sans le texte brut, les mêmes passages tiennent dans
  91 Mio.
- **Ce qui l’a rendu grave.** La croissance de l’historique. Beaucoup de calculs relisaient
  tous les passages : leur durée augmentait donc un peu chaque jour, sans aucun changement
  de code.
- **Résolution.** Partielle. Les totaux par titre et les fiches compressées ([`e5b7fb0`](https://github.com/Hicha-m/track-radio/commit/e5b7fb0))
  évitent de tout relire. La vraie solution, écrire chaque titre une seule fois et le
  désigner par un numéro, est prête sur la branche de refonte.
- **Prévention.** Dessiner les tables avant le premier passage enregistré : un titre a sa
  propre table, un passage ne contient que des numéros et une heure. C’est la
  normalisation vue en cours de SQL.
- **Leçon.** Un index rend une lecture rapide, mais il ne répare pas des tables mal
  découpées. Si on ajoute une copie pour compenser une autre copie, il faut revoir le schéma.

### 3.2 Le déclencheur : tout recalculer toutes les 30 secondes

- **Origine.** Le classement à froid prenait 2,3 s. Le 10 novembre, [`f81b15f`](https://github.com/Hicha-m/track-radio/commit/f81b15f) a donc préparé
  les quatre périodes (24 h, 7 jours, 30 jours, tout) à l’avance. L’idée était bonne :
  la lecture est passée de 251 à 24 ms sur la base d’essai.
- **Le signal manqué.** Dans le même essai, avec 200 000 passages, une préparation prenait
  déjà 5,2 s, à refaire toutes les 30 s. On a noté le gain en lecture sans se demander ce
  que coûterait la préparation avec cinq fois plus de passages.
- **Aggravation.** Le programme recalculait tout, même sans nouveau passage. Avec
  1,1 million de passages, il demandait environ 0,7 cœur et écrivait 15 Go toutes les
  10 minutes. Le serveur n’a qu’un huitième de cœur garanti. Le site, la collecte et les
  mises à jour se disputaient donc un serveur déjà saturé.
- **Résolution.** D’abord n’écrire que les lignes modifiées ([`6a5a10a`](https://github.com/Hicha-m/track-radio/commit/6a5a10a)), puis espacer les
  calculs ([`5a96ff0`](https://github.com/Hicha-m/track-radio/commit/5a96ff0)). Cela ne suffisait pas : chaque passe relisait encore des centaines de
  Mo. La correction décisive ([`4b97b22`](https://github.com/Hicha-m/track-radio/commit/4b97b22)) tient un journal des changements et ne traite que
  les nouveautés. Une actualisation est passée de 8 à 152 s à moins de 0,2 s.
- **Prévention.** Calculer le coût par jour d’une tâche répétée, pas seulement sa durée. Se
  demander : « si l’historique est dix fois plus long, est-ce que ça coûte dix fois plus ? »
- **Leçon.** Un travail de fond doit coûter selon ce qui a changé, jamais selon tout ce qui
  existe. Les tests du dossier `tests/budget` le vérifient maintenant.

### 3.3 Une mesure trop optimiste

- **Origine.** Le banc d’essai du 18 décembre ([`191ddf4`](https://github.com/Hicha-m/track-radio/commit/191ddf4)) tournait sur une machine rapide à
  4 cœurs, sans limite de mémoire. La base entière tenait en mémoire : le coût du disque
  était invisible.
- **Aggravation.** Sur la foi de ces mesures, [`5a96ff0`](https://github.com/Hicha-m/track-radio/commit/5a96ff0) semblait suffire. Une fois en ligne,
  l’accueil est monté à 27 s. Le même commit [`191ddf4`](https://github.com/Hicha-m/track-radio/commit/191ddf4) avait aussi activé une lecture
  directe du fichier (`mmap`) de 256 Mio, alors que le collecteur n’a que 128 Mio : une
  lecture complète passait de 4,4 à 16 Go lus.
- **Résolution.** Refaire la mesure avec les vraies limites (128 Mio, un demi-cœur, cache
  vidé), qui a tout de suite montré le problème, puis désactiver `mmap` pour les workers
  ([`4b97b22`](https://github.com/Hicha-m/track-radio/commit/4b97b22)).
- **Prévention.** Mesurer dès le début avec les limites de la production. Même ainsi, un
  recalcul de 30 s sur le banc a dépassé 25 min en ligne ([`f2dfa61`](https://github.com/Hicha-m/track-radio/commit/f2dfa61)) : il faut aussi
  mesurer après la mise en ligne.
- **Leçon.** Une mesure ne vaut que pour la machine, les données et les limites avec
  lesquelles elle a été faite.

### 3.4 Un seul travail lent bloquait tout le site

Trois erreurs différentes avaient le même effet : une requête lente en bloquait d’autres
qui n’avaient rien à voir.

| Origine | Ce qui bloquait | Correction |
| --- | --- | --- |
| [`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b), 18 oct. | Un verrou gardé pendant tout le calcul d’un classement : même un résultat déjà prêt attendait | [`ec65b5a`](https://github.com/Hicha-m/track-radio/commit/ec65b5a), 9 nov. |
| [`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b), 18 oct. | 2 connexions à la base pour tout le site : une recherche de 25 à 55 s en occupait une | [`191ddf4`](https://github.com/Hicha-m/track-radio/commit/191ddf4) : connexions séparées pour l’affichage et les gros calculs, durée limitée |
| [`a93dc57`](https://github.com/Hicha-m/track-radio/commit/a93dc57), 19 oct. | Des lectures SQL faites directement sur la boucle d’événements | [`611ee3e`](https://github.com/Hicha-m/track-radio/commit/611ee3e), puis [`b7f9ec3`](https://github.com/Hicha-m/track-radio/commit/b7f9ec3), [`201bff4`](https://github.com/Hicha-m/track-radio/commit/201bff4) et [`a2f9008`](https://github.com/Hicha-m/track-radio/commit/a2f9008) |

- **La boucle d’événements, en clair.** Un programme asynchrone n’a qu’un seul serveur en
  salle. Tant qu’il attend la base, il ne sert plus personne. C’est pour cela que
  `/api/version`, qui ne lit pas la base, ne répondait plus non plus.
- **Aggravation.** Quand la base répondait en quelques millisecondes, cela ne se voyait
  pas. Avec un disque saturé et des attentes allant jusqu’à 5 s, tout se figeait. L’erreur
  avait été corrigée pour les logos le 10 novembre ([`611ee3e`](https://github.com/Hicha-m/track-radio/commit/611ee3e)), sans chercher les autres
  endroits identiques : il en restait cinq fonctions, plus des routes d’administration.
- **Prévention.** Chercher toutes les occurrences dès le premier cas trouvé.
- **Leçon.** Un bug corrigé à un endroit est une piste, pas une fin. Un test interdit
  maintenant tout SQL sur la boucle (`tests/budget/test_event_loop.py`).

### 3.5 Une écriture qui empêchait les autres

- **Origine.** SQLite n’accepte qu’une écriture à la fois. Le préparateur prenait ce droit
  dès le début, lisait, calculait, puis écrivait.
- **Aggravation.** En production, une passe durait 11 à 23 s. Les autres programmes
  attendent au plus 5 s, puis échouent avec « database is locked ».
- **Résolution.** Lire et calculer sans verrou, puis ne le prendre que pour écrire
  ([`721bc29`](https://github.com/Hicha-m/track-radio/commit/721bc29)).
- **Prévention.** Tester avec un second programme qui écrit en même temps, ce que fait
  maintenant `tests/integration/test_concurrency.py`.
- **Leçon.** On garde un verrou le temps d’écrire, jamais le temps de réfléchir.

### 3.6 Les autres sources de lenteur

| Problème | Origine | Pourquoi c’est devenu lent | Correction |
| --- | --- | --- | --- |
| Tableau d’administration : 13 s | Deux comptages du catalogue lisant des fiches entières | Les fiches grossissaient avec les réponses des services musicaux | Un seul comptage et un index : 0,2 s ([`43da6d8`](https://github.com/Hicha-m/track-radio/commit/43da6d8)) |
| Titres en cours : 1,6 à 2,4 s | [`eaae603`](https://github.com/Hicha-m/track-radio/commit/eaae603) numérotait tout l’historique pour trouver le dernier titre | Toujours plus de passages | Chercher seulement le dernier par radio ([`02fca4d`](https://github.com/Hicha-m/track-radio/commit/02fca4d)) |
| Image d’une radio : 10 s | [`319096c`](https://github.com/Hicha-m/track-radio/commit/319096c) téléchargeait le site de la radio pendant la visite, une radio à la fois | Cache perdu à chaque redémarrage | Image cherchée d’avance et enregistrée ([`191ddf4`](https://github.com/Hicha-m/track-radio/commit/191ddf4)) |
| Modifier la liste noire : classement indisponible | [`f81b15f`](https://github.com/Hicha-m/track-radio/commit/f81b15f) refaisait tout le calcul | Plus de 25 min en production | Ne changer que le titre concerné : 1 à 7 s ([`97c117b`](https://github.com/Hicha-m/track-radio/commit/97c117b)) |
| Collecteur : 23 Gio lus en 4 h 40 | Recherche des fiches à enrichir toutes les 20 s, sans index | Fiches de 27 Kio à traverser | Index et fiches réorganisées ([`e5b7fb0`](https://github.com/Hicha-m/track-radio/commit/e5b7fb0)) |
| Titres qui montent : plus de 10 s | Nouvelle page du 28 décembre ([`e8d4e46`](https://github.com/Hicha-m/track-radio/commit/e8d4e46)) | Première lecture après une mise à jour, disque froid | Index existant, et ancienne réponse servie pendant le calcul ([`ce04817`](https://github.com/Hicha-m/track-radio/commit/ce04817)) |

La dernière ligne montre que le problème peut revenir : quatre jours après les
corrections, une nouvelle page relisait encore trop de données.

## 4. Les déploiements bloqués

### 4.1 Cinq semaines sans pouvoir mettre à jour

- **Origine.** Depuis [`a0bdb48`](https://github.com/Hicha-m/track-radio/commit/a0bdb48) (18 octobre), chaque mise à jour commence par une
  sauvegarde complète. C’est une bonne règle, et elle prenait moins de 2 minutes.
- **Aggravation.** La base a grossi. Le 14 novembre, une première mise à jour est coupée au
  bout du temps permis. [`49aa75a`](https://github.com/Hicha-m/track-radio/commit/49aa75a) change alors de méthode, mais échoue tout de suite : le
  conteneur interdit d’écrire à l’endroit choisi. [`3e067cb`](https://github.com/Hicha-m/track-radio/commit/3e067cb) corrige ce point, mais la
  nouvelle copie, faite par petits morceaux, **recommence à zéro à chaque écriture** d’un
  autre programme. Sur un site actif, elle ne finit jamais.
- **Effet.** Le site est resté sur la version du 12 novembre jusqu’au 18 décembre, avec le
  préparateur qui le ralentissait un peu plus chaque jour.
- **Résolution.** Copier en une fois, en arrêtant d’abord la collecte ([`bc67b17`](https://github.com/Hicha-m/track-radio/commit/bc67b17)). Le
  lendemain, le contrôle de la copie dépassait à son tour les 15 minutes : il est
  maintenant limité à 7 ([`5a96ff0`](https://github.com/Hicha-m/track-radio/commit/5a96ff0)).
- **Prévention.** Essayer la sauvegarde sur une base de taille réelle, pendant que d’autres
  programmes écrivent. Traiter un déploiement en échec comme une panne : ici, il est resté
  sans suite pendant cinq semaines.
- **Leçon.** Si on ne peut plus déployer, on ne peut plus rien réparer. C’est la première
  chose à remettre en marche.

### 4.2 Des échecs qui ne voulaient pas dire la même chose

Entre le 18 décembre à 21 h et le 21 décembre à 5 h, 11 mises à jour sur 14 sont marquées en
échec. Pourtant, seules deux n’ont rien installé. Dans les autres, la nouvelle version était
en place, mais un contrôle final échouait.

- **Last.fm.** [`0afb951`](https://github.com/Hicha-m/track-radio/commit/0afb951) arrêtait la mise à jour si la recherche Last.fm échouait. En
  décembre, Last.fm a réservé cette recherche aux comptes payants. Une fonction secondaire
  bloquait donc tout, avec un message qui ne disait pas pourquoi. Corrigé par [`9d40801`](https://github.com/Hicha-m/track-radio/commit/9d40801) (ne
  bloque plus) et [`94dc2e2`](https://github.com/Hicha-m/track-radio/commit/94dc2e2) (cause affichée).
- **Mise à jour de la base trop longue.** La migration de [`4b97b22`](https://github.com/Hicha-m/track-radio/commit/4b97b22) a dépassé les 7 minutes
  d’attente. Le site a démarré, mais la collecte est restée éteinte. Corrigé par [`b7f9ec3`](https://github.com/Hicha-m/track-radio/commit/b7f9ec3).
- **Serveur encore lent.** Les contrôles de YouTube, de la collecte et de la recherche de
  pochettes échouaient parce que le serveur était saturé ou en train de redémarrer. Délais
  revus dans [`5f9da81`](https://github.com/Hicha-m/track-radio/commit/5f9da81), [`a2f9008`](https://github.com/Hicha-m/track-radio/commit/a2f9008) et [`afbb0cd`](https://github.com/Hicha-m/track-radio/commit/afbb0cd).
- **Prévention.** Séparer « l’application ne marche pas » (bloquant) de « un service
  extérieur ne répond pas » (simple avertissement).
- **Leçon.** Une alarme qui sonne pour tout finit par ne plus être écoutée.

### 4.3 Le disque presque plein

- **Origine.** Chaque mise à jour gardait sa sauvegarde pour toujours ([`a0bdb48`](https://github.com/Hicha-m/track-radio/commit/a0bdb48)). Au début,
  c’étaient de petits fichiers compressés.
- **Aggravation.** Depuis [`49aa75a`](https://github.com/Hicha-m/track-radio/commit/49aa75a), chaque copie pesait autant que la base, environ
  1,4 Gio. Les nombreuses mises à jour de décembre en ont accumulé 16 : le disque était
  plein à 95 % le 22 décembre.
- **Résolution.** Garder seulement les dernières copies et refuser de déployer si la place
  manque ([`5cbc4f7`](https://github.com/Hicha-m/track-radio/commit/5cbc4f7), [`e5b7fb0`](https://github.com/Hicha-m/track-radio/commit/e5b7fb0)). Le nettoyage ne se faisait pas quand un contrôle échouait :
  corrigé par [`b26b32a`](https://github.com/Hicha-m/track-radio/commit/b26b32a).
- **Prévention et leçon.** Tout ce qui s’ajoute automatiquement (copies, journaux, images)
  doit avoir une limite dès le premier jour.

### 4.4 Des tests qui échouaient au hasard

- **Origine.** Quelques tests supposaient qu’une action était finie sans l’attendre : lecture
  audio, second navigateur, passage daté de la seconde en cours.
- **Aggravation.** Depuis [`290a6f8`](https://github.com/Hicha-m/track-radio/commit/290a6f8), les tests dans un navigateur bloquent la mise en ligne.
  Sur une machine lente, un test fragile empêchait donc de livrer une correction.
- **Résolution.** Attendre un état précis plutôt qu’une durée ([`bd3822a`](https://github.com/Hicha-m/track-radio/commit/bd3822a), [`82e0e55`](https://github.com/Hicha-m/track-radio/commit/82e0e55),
  [`dd3c639`](https://github.com/Hicha-m/track-radio/commit/dd3c639)).
- **Leçon.** Un test instable est un vrai bug. Le relancer jusqu’à ce qu’il passe cache le
  problème.

## 5. Les pannes de collecte

### 5.1 La collecte arrêtée alors que le conteneur tournait

- **Origine.** Enrichissement, recherche YouTube et collecte partagent un processus depuis
  [`a93dc57`](https://github.com/Hicha-m/track-radio/commit/a93dc57), avec du SQL sur la boucle d’événements (voir 3.4).
- **Aggravation.** Le 20 décembre, le dernier signe de vie datait de 14 à 27 minutes. Les
  priorités d’enrichissement recomptaient en plus une semaine de passages chaque minute.
- **Résolution.** [`201bff4`](https://github.com/Hicha-m/track-radio/commit/201bff4) : SQL déplacé dans des threads et lecture du classement déjà prêt.
- **Prévention.** Surveiller que le travail avance, pas seulement que le programme est lancé.
- **Leçon.** « Le conteneur tourne » ne veut pas dire « le service fonctionne ».

### 5.2 Un programme tué par son propre rapport d’erreur

- **Origine.** [`3d875f3`](https://github.com/Hicha-m/track-radio/commit/3d875f3) (6 novembre) enregistre l’état des workers dans la base.
- **Aggravation.** Si la base était verrouillée, une première écriture échouait. Le
  programme voulait alors noter cette erreur… dans la même base verrouillée. Cette seconde
  erreur n’était pas prévue et arrêtait tout : 7 redémarrages en 15 h. Le conteneur
  paraissait sain, car le signe de vie était renouvelé à chaque démarrage.
- **Résolution.** Un échec du rapport est écrit dans le journal et n’arrête plus rien
  ([`a2f9008`](https://github.com/Hicha-m/track-radio/commit/a2f9008)).
- **Prévention.** Tester ce qui se passe quand la gestion d’erreur échoue elle-même.
  Ce qui tenait le verrou plus de 5 s n’a pas été établi avec certitude.
- **Leçon.** La surveillance ne doit jamais pouvoir faire tomber ce qu’elle surveille.

### 5.3 Skyrock : le son marchait, pas les titres

- **Origine.** Les titres étaient lus dans le flux audio (ICY).
- **Aggravation.** Début novembre, quatre flux testés envoyaient bien le son mais aucun titre
  utilisable. Avant [`f1b5a94`](https://github.com/Hicha-m/track-radio/commit/f1b5a94), aucun journal par radio ne permettait de le voir. La raison du
  côté de Skyrock n’est pas connue.
- **Résolution.** Lire les horaires publiés par Skyrock, en une demande commune à ses
  18 radios ([`b4d012d`](https://github.com/Hicha-m/track-radio/commit/b4d012d)), et respecter les délais demandés par les serveurs ([`0ee7798`](https://github.com/Hicha-m/track-radio/commit/0ee7798)).
- **Leçon.** Avant de corriger, construire le moyen de voir. Ici, le diagnostic a précédé la
  correction, et c’est ce qui a permis de trouver.

### 5.4 Europe 2 et RFM : trois jours sans nouveaux titres

- **Origine.** [`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b) et [`0eaf0a0`](https://github.com/Hicha-m/track-radio/commit/0eaf0a0) lisaient les titres sur une page de leur site. Cette
  page s’est figée le 20 décembre au matin.
- **Aggravation.** La page répondait toujours normalement, avec le même vieux titre. Rien ne
  signalait donc d’erreur. La panne a été trouvée le 23 décembre, par hasard, pendant un
  autre travail.
- **Résolution.** Lire les titres dans le flux ([`d238914`](https://github.com/Hicha-m/track-radio/commit/d238914)). Le correctif marchait sur le mini
  PC, mais pas sur le serveur : chaque connexion y commençait par une publicité sans titre.
  [`f5601af`](https://github.com/Hicha-m/track-radio/commit/f5601af) lit cette publicité jusqu’au bout. Les titres manqués sont perdus.
- **Prévention.** Une alerte quand une radio ne donne aucun nouveau titre pendant quelques
  heures. **Elle n’existe toujours pas** : la surveillance vérifie seulement qu’au moins une
  radio fonctionne.
- **Leçon.** « Réponse 200 » ne veut pas dire « données à jour ». Et un correctif qui dépend
  du réseau se vérifie depuis le serveur, pas depuis un autre ordinateur.

### 5.5 La recherche de vidéos toujours interrompue

- **Origine.** [`da32ae2`](https://github.com/Hicha-m/track-radio/commit/da32ae2) lançait un nouveau programme à chaque recherche, avec 25 s maximum.
- **Aggravation.** Sur le serveur, rien que charger l’outil prenait plus de 2 minutes. Il
  était donc arrêté avant d’avoir commencé, puis relancé de zéro : du processeur dépensé sans
  résultat.
- **Résolution.** Le garder ouvert ([`afbb0cd`](https://github.com/Hicha-m/track-radio/commit/afbb0cd)) et le préparer avant la première recherche
  ([`c434643`](https://github.com/Hicha-m/track-radio/commit/c434643)) : 4 à 5 s par recherche.
- **Leçon.** Une limite de temps se choisit d’après une mesure sur le vrai serveur. Si tout
  échoue au même délai, c’est souvent le délai qui est faux.

## 6. Les données fausses

### 6.1 Des passages comptés deux fois

- **Origine.** Le projet a commencé sur PostgreSQL, puis [`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b) l’a fait passer à SQLite.
  Une protection ajoutée ensuite ([`a7a8b9e`](https://github.com/Hicha-m/track-radio/commit/a7a8b9e)) verrouille la radio pendant l’enregistrement,
  mais SQLite ignore ce type de verrou. Deux collectes simultanées pouvaient donc voir
  toutes les deux « nouveau titre » et l’écrire deux fois.
- **Aggravation.** Depuis [`3d875f3`](https://github.com/Hicha-m/track-radio/commit/3d875f3), une erreur pouvait interrompre un tour de collecte en
  laissant une partie continuer en arrière-plan, pendant que le tour suivant démarrait. Les
  collectes simultanées devenaient plus probables sur un serveur lent. S’y ajoutaient les
  titres repris après un jingle, comptés comme une nouvelle diffusion.
- **Résolution.** Une seule écriture à la fois, attente de la fin de chaque tour et reprise
  après jingle reconnue ([`5e6d1e8`](https://github.com/Hicha-m/track-radio/commit/5e6d1e8)). Le 28 décembre, 1 237 doublons ont été retirés de
  l’historique, avec une copie gardée.
- **Prévention.** Une règle d’unicité dans la base : elle refuse un doublon même si le code
  se trompe. Rejouer aussi les tests de concurrence après un changement de moteur.
- **Leçon.** Changer de base de données change aussi les garanties, même si le code compile.

### 6.2 Des slogans comptés comme des chansons

- **Origine.** Les radios envoient aussi des noms d’émission et des slogans dans le champ
  « titre ». Tout était enregistré comme de la musique.
- **Aggravation.** La liste noire ([`def39a7`](https://github.com/Hicha-m/track-radio/commit/def39a7)) comparait le texte exact. Un « ! » en moins
  suffisait pour y échapper : 1 056 passages au 23 décembre.
- **Résolution.** Des règles reconnaissent ces textes, la ponctuation est ignorée et les cas
  douteux sont proposés à l’administrateur ([`5e6d1e8`](https://github.com/Hicha-m/track-radio/commit/5e6d1e8)). 66 libellés, soit 16 669 passages,
  ont été reconnus comme n’étant pas de la musique. Ils sont masqués, pas supprimés.
- **Leçon.** Une donnée venue de l’extérieur doit être vérifiée et classée avant d’être
  comptée.

### 6.3 De faux nouveaux passages et des fiches mélangées

| Problème | Cause | Correction |
| --- | --- | --- |
| Fun Radio : mauvais titre lu | Le premier titre de la page était pris, pas le plus récent, et un seul style de guillemets était compris | [`bfa3aef`](https://github.com/Hicha-m/track-radio/commit/bfa3aef) |
| Ancien titre compté comme nouveau | Un message sans heure effaçait le repère du dernier titre daté | [`43eb22e`](https://github.com/Hicha-m/track-radio/commit/43eb22e) |
| Même chanson sur plusieurs lignes du classement | Regroupement par texte exact, sensible aux majuscules | [`bd387fc`](https://github.com/Hicha-m/track-radio/commit/bd387fc) |
| Genres ou extrait restant d’une autre version | La fiche n’était pas entièrement remise à zéro | [`2644fbc`](https://github.com/Hicha-m/track-radio/commit/2644fbc), [`cb15262`](https://github.com/Hicha-m/track-radio/commit/cb15262) |
| Titre sans pochette alors qu’elle existe | Refus dès qu’un titre était sur plusieurs albums | [`97db62b`](https://github.com/Hicha-m/track-radio/commit/97db62b) |
| Heure de début impossible (avant 1970) | Valeur de Radio France acceptée sans contrôle | [`cfe4baa`](https://github.com/Hicha-m/track-radio/commit/cfe4baa) |

Pour Mouv’, des anomalies ont été signalées en octobre. Leur cause reste une hypothèse.

## 7. Les autres bugs

| Bug | Origine | Correction | À retenir |
| --- | --- | --- | --- |
| « Toutes les radios » donnait une erreur | Le formulaire envoie un champ vide, l’API attendait un nombre | [`94d7f1d`](https://github.com/Hicha-m/track-radio/commit/94d7f1d) | Tester la page, pas seulement l’API |
| N’importe qui pouvait ajouter une radio, donc une adresse que le serveur allait appeler | Route ouverte dans [`d7b236e`](https://github.com/Hicha-m/track-radio/commit/d7b236e) (11 oct.) | Réservée à l’administrateur, adresses vérifiées ([`6f0a03b`](https://github.com/Hicha-m/track-radio/commit/6f0a03b)) | Protéger une route dès sa création |
| Déploiement en échec le 19 octobre | Port 80 retiré, mais le contrôle final l’utilisait encore | Mise en place du tunnel ([`a287b31`](https://github.com/Hicha-m/track-radio/commit/a287b31), [`19616a9`](https://github.com/Hicha-m/track-radio/commit/19616a9)) | Changer le contrôle en même temps que le réseau |
| Volume remis à zéro au lancement d’une vidéo | Valeur lue avant que le lecteur YouTube soit prêt | [`df5f535`](https://github.com/Hicha-m/track-radio/commit/df5f535) | « Pas encore prêt » n’est pas « zéro » |
| Choix YouTube absents des sauvegardes | Nouvelles tables oubliées dans l’export ([`3d875f3`](https://github.com/Hicha-m/track-radio/commit/3d875f3)) | [`ee06406`](https://github.com/Hicha-m/track-radio/commit/ee06406) | Toute nouvelle table doit entrer dans la sauvegarde |
| Vérification YouTube cassée au déploiement | Fonction modifiée, script de déploiement oublié | [`b45dded`](https://github.com/Hicha-m/track-radio/commit/b45dded) | Les scripts sont aussi du code à tester |
| Radio coupée sans reprise | Aucune reconnexion après une erreur du flux | Trois essais espacés ([`b4d012d`](https://github.com/Hicha-m/track-radio/commit/b4d012d)) | Prévoir la coupure réseau |
| Deux erreurs 500 avec des valeurs extrêmes | Nombre trop grand pour SQLite, nombre infini | [`f262e4a`](https://github.com/Hicha-m/track-radio/commit/f262e4a) | Les tests aléatoires trouvent ce qu’on n’imagine pas |
| `null` changé en texte à la restauration | Conversion JSON dans l’import | [`091352c`](https://github.com/Hicha-m/track-radio/commit/091352c) | Comparer la copie restaurée à l’original |
| Mémoire de l’API qui montait sans fin (341 Mio) | Fragmentation de la mémoire entre threads, pas une fuite du code | Réglage de l’allocateur : 113 Mio, stable ([`a711ffc`](https://github.com/Hicha-m/track-radio/commit/a711ffc)) | Mesurer la cause avant de chercher une fuite dans le code |
| Diagnostic interrompu qui ralentissait le site | Le programme lancé restait actif sur le serveur | Durée limitée ([`1d44fcd`](https://github.com/Hicha-m/track-radio/commit/1d44fcd)) | Un outil de mesure peut aussi causer une panne |
| Dépendances avec failles connues | Versions figées puis dépassées | [`2e9d501`](https://github.com/Hicha-m/track-radio/commit/2e9d501), [`0c77109`](https://github.com/Hicha-m/track-radio/commit/0c77109), [`ccf342f`](https://github.com/Hicha-m/track-radio/commit/ccf342f) | L’audit automatique doit tourner à chaque envoi |

Les commits [`d7b236e`](https://github.com/Hicha-m/track-radio/commit/d7b236e) et [`3c2e1cb`](https://github.com/Hicha-m/track-radio/commit/3c2e1cb) du premier jour ont des titres trop vagues (« filtre »,
« fix contener ») pour reconstituer précisément ce qu’ils corrigeaient.

## 8. Ce que ces incidents ont en commun

1. **Rien n’était cassé au départ.** Presque tous ces choix marchaient avec peu de données.
   C’est la croissance de l’historique qui les a transformés en pannes.
2. **Les problèmes se sont nourris entre eux.** Base lourde, donc calculs longs, donc disque
   saturé, donc verrous plus longs, donc collecte arrêtée et mises à jour impossibles.
3. **Des corrections ont créé des pannes.** Classements préparés, sauvegarde par morceaux,
   `mmap` : chacune réglait un vrai problème, mais n’avait pas été essayée dans les
   conditions réelles.
4. **On a traité les symptômes avant la cause.** Index, caches et calculs d’avance ont fait
   gagner du temps, mais le schéma n’a été remis en question que le 23 décembre.
5. **Les pannes étaient silencieuses.** Conteneur « sain », réponse 200, page en cache :
   tout semblait aller bien.

### Les règles à garder

| Avant de… | Se demander |
| --- | --- |
| Créer une table | Est-ce que j’écris deux fois la même information ? |
| Ajouter une tâche répétée | Combien coûte-t-elle par jour, et avec dix fois plus de données ? |
| Croire une mesure | Est-ce la même machine, la même mémoire et la même taille de base qu’en ligne ? |
| Fermer un bug | Est-ce que la même erreur existe ailleurs ? Quel test l’empêche de revenir ? |
| Appeler un service extérieur | Que se passe-t-il s’il est lent, absent, payant ou figé ? |
| Garder un fichier automatiquement | Quand est-il supprimé ? |
| Dire « c’est réparé » | L’ai-je vérifié sur le vrai site ? |

### Ce qui protège déjà le projet

- Des tests de coût, de concurrence, d’intégrité et de charge, ajoutés le 21 décembre
  ([tests.md](tests.md)). Ils bloquent la mise en ligne, sauf ceux de charge, lancés chaque
  semaine.
- Un contrôle du site après chaque mise à jour, puis régulièrement.
- Aucune mise à jour du serveur si rien d’exécuté n’a changé ([`ccf342f`](https://github.com/Hicha-m/track-radio/commit/ccf342f)).

## 9. Ce qui reste à faire

Ces points ne sont pas corrigés au 29 décembre 2026, du plus utile au moins urgent.

1. **Finir la refonte de la base.** C’est la seule correction de la cause de fond (3.1). La
   base pèse encore environ 1,5 Gio.
2. **Alerter quand une radio n’a plus de nouveaux titres** (5.4). La même panne pourrait
   encore passer inaperçue.
3. **Rendre la surveillance vraiment régulière.** Elle est prévue toutes les heures, mais
   GitHub ne l’a lancée que 31 fois en huit jours, soit environ toutes les 6 heures. Un
   déclencheur sur un serveur serait plus fiable.
4. **Interdire les doublons dans la base** avec une règle d’unicité, en plus du code (6.1).
5. **Mesurer cent visiteurs sur `arm`.** Les essais de charge ont été faits sur le mini PC.

### Modèle pour le prochain incident

```markdown
### Nom court du problème

- **Constat.** Ce que l’on voyait, depuis quand, comment on l’a appris.
- **Origine.** Le commit ou l’événement de départ, et pourquoi ce choix semblait bon.
- **Aggravation.** Ce qui l’a transformé en panne.
- **Résolution.** Le commit, et la mesure avant et après.
- **Prévention.** Ce qui l’aurait évité, et le test ajouté.
- **Leçon.** Une phrase utile pour un autre projet.
```
