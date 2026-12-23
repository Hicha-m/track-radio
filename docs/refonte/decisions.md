# Journal des décisions

Une ligne par choix, la plus récente en bas. « Abandonné » : ne pas refaire sans élément
nouveau.

| Date | Essai ou question | Décision | Pourquoi |
| --- | --- | --- | --- |
| 2026-10 à 12 | Titre et artiste recopiés dans chaque passage, puis dans des index couvrants | **Abandonné** | Rapide à écrire au début ; la base grossit avec les passages et chaque recherche les relit tous |
| 2026-11 à 12 | Classements préparés, journal des changements (quatre tables) | **À retirer** à l’étape 3 | Compensaient les tables trop lourdes ; un classement direct prend 15 à 26 ms |
| 2026-12-23 | Caches et calculs à tour de rôle pour 100 visiteurs | Gardé à part (`perf/100-visiteurs`), non mis en ligne | Efficace pour l’accueil (89 s → 0,3 s à la vitesse de la production), sans effet sur la recherche (15 → 16 s) : le fond du problème est la base |
| 2026-12-23 | Changer de moteur sans changer les tables | **Abandonné** | Recherche 898 → 396 ms avec PostgreSQL ; 898 → 14 ms en refaisant les tables sous SQLite |
| 2026-12-23 | SQLite ou PostgreSQL | **SQLite** | Un seul serveur, une base petite et surtout lue, aucun service de plus en mémoire. À revoir si plusieurs serveurs doivent écrire |
| 2026-12-23 | MongoDB, Redis | **Écartés** | Données relationnelles ; à ces temps de réponse, un cache externe coûterait plus qu’il n’apporte |
| 2026-12-23 | Totaux par jour, radio et titre | **Abandonné** | Plus lent que compter les passages (53 ms contre 29 ms sur 30 jours) |
| 2026-12-23 | Plusieurs artistes par titre | **Un seul**, tel que crédité | Découper « A & B » se trompe sur les noms de groupes. Le découpage ne sert qu’à reconnaître deux écritures |
| 2026-12-23 | Passage relié au titre, écriture perdue (schéma v1) | **Remplacé** par `spellings` (v2) | Un regroupement erroné n’aurait pas pu être défait |
| 2026-12-23 | Regrouper par numéro Deezer | **Suggestion seulement** | Une chanson et sa version gospel portaient le même numéro |
| 2026-12-23 | Colonne « masqué » et liste noire comparant le texte | **Remplacées** par `tracks.kind` | Il s’agit d’émissions et de slogans, pas de titres à cacher ; une ponctuation différente échappait à la règle |
| 2026-12-23 | Garder le texte brut des radios | **Retiré** | ≈ 183 Mio, répété. Le détail « texte brut » de la recherche et son filtre disparaîtront. L’identifiant d’événement utile au collecteur reste sur la radio |
| 2026-12-23 | Garder toutes les propositions des catalogues | Seulement celles **à départager** | ≈ 45 % de la base ; on peut les redemander au service |
| 2026-12-23 | Index plein texte (FTS5, mots et trigrammes) | **Pas maintenant** | 0,1 ms au lieu de 2 ms, mais une table de plus à tenir. À reprendre si le catalogue dépasse ≈ 200 000 titres |
| 2026-12-23 | Quitter micro1 pour un serveur plus rapide | **Rester** sur micro1 | Petit projet : c’est à la base d’être légère. À revoir selon les mesures de l’étape 4 |
| 2026-12-23 | `kind` : colonne ou table | **Colonne** avec valeurs autorisées | Quatre valeurs fixes, sans information propre. Une table deviendrait utile si l’administrateur pouvait en créer |
| 2026-12-23 | Base vectorielle (pgvector) pour les titres proches | **Écartée** | Elle compare surtout des sens ; ici ce sont des lettres. Les morceaux de trois lettres suffisent, en 1 ms, sans service de plus |
| 2026-12-23 | Identifiant extérieur comme clé d’un titre (ISRC, Deezer) | **Écarté** | Absent pour près de la moitié des titres et parfois faux. Clé interne, numéros extérieurs à côté |
| 2026-12-23 | Noms `search` et `slug` | Renommés `name_key`, `search_text`, `code` | Les anciens noms ne disaient pas à quoi ils servent |
