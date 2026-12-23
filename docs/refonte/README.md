# Refonte de la base de données

But : une base petite et rapide, qui tienne sur le serveur actuel (≈ 1/8 de cœur,
1 Go de mémoire). On avance par essais mesurés. Une piste abandonnée est gardée dans
[decisions.md](decisions.md) avec sa raison, pour ne pas la refaire.

| Étape | État |
| --- | --- |
| 1. Constat et schéma | version 2, à valider |
| 2. Migration sur une copie des données | à faire |
| 3. Adaptation du site et des collecteurs | à faire |
| 4. Tests complets, 100 visiteurs à la vitesse de la production | à faire |
| 5. Mise en ligne avec retour arrière | à faire |

Le site en ligne n’a pas changé.

## Constat (sauvegarde du 23 décembre 2026)

389 758 passages, 26 radios, 22 404 titres, 1 427 Mio. Une musique jouée 5 000 fois a
son titre et son artiste écrits 5 000 fois, puis recopiés dans plusieurs index.

| Ce qui prend la place | Mio |
| --- | ---: |
| Fiches, dont 306 de paroles proposées pour des titres déjà validés | 669 |
| Passages, dont ≈ 183 de texte brut reçu des radios | 313 |
| Index des passages | 224 |
| Classements préparés et leurs index | 39 |

Autres problèmes trouvés :

- **Titres en double** : 588 identités de trop, pour des écarts d’écriture (majuscules,
  ponctuation, « feat. », ordre des artistes). Leurs passages sont comptés à part.
- **Masquage incomplet** : la liste noire ne contient que des slogans et des émissions.
  Elle compare le texte : une ponctuation différente suffit pour y échapper. 1 056
  passages non musicaux entrent ainsi dans les statistiques.
- **Passages trop rapprochés** : 2 695 fois le même titre sur la même radio en moins de
  3 minutes. À examiner à l’étape 2, sans suppression automatique.
- **Files d’attente** : 9 446 recherches de pochette en erreur, 16 062 recherches de
  vidéo jamais faites. Trois tables gèrent chacune leur propre file.

## Schéma, version 2

![Schéma relationnel](schema.svg)

Définition exacte, avec règles et index : [schema.sql](schema.sql). SQLite n’applique
pas les tailles `TEXT(300)` ; elles sont imposées par des règles `CHECK`.

- **Un titre est écrit une fois.** `spellings` garde chaque façon de l’écrire ; un
  passage pointe vers son écriture. Regrouper ou séparer deux titres modifie une ligne,
  sans toucher aux passages et sans rien perdre.
- **Le compteur « +1 » est tenu par la base** à chaque ajout, correction ou suppression.
- **`kind` remplace la liste noire** : musique, émission, publicité ou jingle. Les
  statistiques ne lisent que `music`, et toutes les écritures suivent leur titre.
- **Un titre a un artiste au plus**, tel qu’il est crédité (« A & B » est un crédit).

### Arrivée d’un passage

1. Chercher l’écriture exacte (artiste, titre) par son index unique.
2. Inconnue : chercher `match_key` (artistes triés, titre sans accent, ponctuation ni
   « feat. ») et rattacher la nouvelle écriture au titre trouvé.
3. Toujours rien : créer le titre et son écriture.
4. Ajouter le passage ; la base augmente le compteur.

L’étape 1 suffit presque toujours : 0,006 ms. Ajouter le passage : 0,04 ms.

### Même musique ou non ?

- Même `match_key` : regroupement automatique. Aucun des groupes obtenus ne réunit deux
  ISRC connus différents. Remix, live et versions restent séparés.
- L’identifiant unique est **le nôtre** (`tracks.id`) : aucun numéro extérieur n’existe
  pour tous les titres (≈ 49 % ont un ISRC, ≈ 55 % une fiche Deezer ou iTunes).
- Même numéro Deezer ou iTunes, écriture différente (25 cas) : proposé à
  l’administrateur. Le numéro seul se trompe parfois, par exemple entre une chanson et
  sa version gospel.

- Écriture très proche (morceaux de trois lettres en commun, 1 ms par titre) : proposée
  aussi. La ressemblance ne décide pas : « Titre » et « Titre, pt. 2 » se ressemblent
  plus (0,84) que deux écritures d’un même artiste (0,70).

### Recherche

L’index `tracks_by_popularity` range les titres du plus au moins diffusé.

- **Autocomplétion** : lire cet index et s’arrêter à 8 résultats. Plus un titre est
  populaire, plus la réponse est rapide.
- **Recherche complète** (Entrée) : le même index, lu jusqu’au bout.

### Normalisation

- 1re forme : une valeur par case (plus de listes dans une cellule ; seules les
  réponses des services externes restent en JSON).
- 2e et 3e formes : chaque information ne dépend que de la clé de sa table. L’artiste ne
  dépend pas du passage, il n’y est donc plus.
- Exceptions voulues, marquées ∑ : `plays`, `first_at`, `last_at` et `search_text` se
  déduisent d’autres tables. Elles évitent de tout relire, et la base les tient à jour
  (`search_text` l’est par l’application).

## Idée suivante : dire si une radio passe de la pub

Le but est de rendre le site utile, au-delà des classements. Premiers indices :

- **Le flux l’annonce parfois.** Sur une radio testée parmi neuf, les métadonnées
  contiennent `adw_ad='true'` et la durée de chaque annonce. Vu seulement au début de
  l’écoute (`preroll`) ; à vérifier pendant une coupure normale.
- **Les trous entre les titres.** Heure du titre suivant moins durée du titre : ≈ 8 à
  20 minutes par heure sans musique selon la radio. Cela mélange pub, animateur et
  infos, et 16 à 62 % des durées sont inconnues : un indice, pas une preuve.

Prochaine expérience, hors de cette refonte : suivre les métadonnées de quelques flux
pendant 24 heures. Les tables seront ajoutées si le signal est fiable.

## Mesures

Tous les passages réels chargés dans le schéma, sur le mini PC (médianes) :

| | Résultat |
| --- | ---: |
| Taille totale | 91 Mio au lieu de 1 427 |
| Passages retrouvés à l’identique | 389 758 sur 389 758 |
| Compteurs faux après 9 300 ajouts, corrections, suppressions et regroupements | 0 |
| Autocomplétion | 0,03 à 1,8 ms |
| Recherche complète | 0,07 à 1,8 ms |
| Classement 24 h, 7 jours, 30 jours | 15, 17, 26 ms |
| Classement de tout l’historique | 0,01 ms |

Limites : l’essai ne reprend pas encore les vidéos YouTube ni les recherches de
pochettes. Le serveur en ligne a été mesuré jusqu’à 33 fois plus lent que le mini PC :
compter alors ≈ 60 ms par recherche et moins d’une seconde par classement. À vérifier à
l’étape 4.
