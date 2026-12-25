# Stratégie de tests

Chaque couche répond à une question différente. Les couches automatiques tournent
en CI à chaque push ; un échec bloque le déploiement (le CD ne part que d'une CI
verte). La recette manuelle (UAT) est dans [recette.md](recette.md).

## Pyramide

```
                 ▲  moins nombreux, plus lents, plus proches de l'utilisateur
        E2E (22)      parcours complets dans Chromium, ordinateur et mobile
     Acceptation (8)  critères du PRD sur la pile réelle
  Intégration, smoke, contrat, sécurité, intégrité, budget
        Unitaires (~600) et fuzzing (propriétés Hypothesis)
                 ▼  nombreux, rapides, isolés
```

| Couche | Dossier, marqueur | Question | Lancer |
| --- | --- | --- | --- |
| Unitaire | `tests/*.py`, `unit` | Une fonction ou un composant fait-il ce qu'il doit, cas limites compris ? | `pytest -m unit` |
| Intégration | `tests/integration`, `integration` | Collecteur, préparateur, API et administration fonctionnent-ils ensemble sur une base construite par les vraies migrations, y compris pendant qu'un autre processus écrit ? | `pytest -m integration` |
| Budget (performance déterministe) | `tests/budget`, `budget` | Le coût SQL de ce qui tourne chaque minute ou à chaque visite reste-t-il indépendant de la longueur de l'historique ? Aucune coroutine ne fait-elle de SQL sur la boucle d'événements ? | `pytest -m budget` |
| Contrat | `tests/contract`, `contract` | Les réponses gardent-elles la forme que lit le navigateur ? Une route ou un paramètre a-t-il disparu ? | `pytest -m contract` |
| Fuzzing | `tests/fuzz`, `fuzz` | Des entrées aléatoires, invalides ou extrêmes (Unicode, nombres hors limites, JSON tronqué) provoquent-elles une erreur 500 ou un plantage ? | `pytest -m fuzz` (CI : 300 cas par test) |
| Sécurité | `tests/security`, `security` | Contrôle d'accès de chaque route d'administration, CSRF, cookie, force brute, XSS, injection SQL, traversée de chemins, redirection ouverte, en-têtes, limites | `pytest -m security` |
| Intégrité | `tests/integrity`, `integrity` | Migrations, sauvegarde, export/import et archivage conservent-ils chaque ligne (sommes de contrôle, `PRAGMA integrity_check`) ? Les classements égalent-ils toujours un recomptage complet ? | `pytest -m integrity` |
| Fumée (smoke) | `tests/smoke`, `smoke`, `scripts/smoke.py` | L'application démarre-t-elle et ses fonctions de base répondent-elles ? | `python scripts/smoke.py <url>` |
| Acceptation | `tests/acceptance`, `acceptance` | Les règles et décisions du PRD (§4, F01…, D02, D03) sont-elles tenues ? | `pytest -m acceptance` |
| Bout en bout (E2E) | `tests/e2e`, `e2e`, `tests/browser_*.py` | Un vrai parcours dans un vrai navigateur aboutit-il ? | `playwright install chromium` puis `pytest -m e2e` |
| Non-régression | toute la suite ; marqueur `regression` sur les tests écrits pour un incident | Rien d'existant n'est-il cassé ? Un incident passé peut-il revenir ? | `pytest` ; `pytest -m regression` |
| Sanité | marqueur `sanity` (24 tests, ~15 s) | Les derniers correctifs tiennent-ils, juste après un correctif ou un déploiement ? | `pytest -m sanity` |

Les tests d'une couche ne remplacent pas ceux d'une autre : un test unitaire
vert ne dit rien du comportement sous un verrou d'écriture tenu par un autre
processus ; seul le test d'intégration le montre.

## Performance, charge, stress, pic, endurance

`scripts/perf/profiles.py` lance un vrai serveur et le préparateur sur une base
synthétique (`scripts/perf/generate.py`), éventuellement sous les limites des
conteneurs de production (`--server-prefix "systemd-run --user --scope -p CPUQuota=50% -p MemoryMax=512M"`),
et mesure latences, erreurs, CPU et mémoire anonyme de chaque processus.

| Profil | Ce qui est vérifié |
| --- | --- |
| `load` | N visiteurs : p95 de la page complète et taux d'erreur sous leurs seuils |
| `stress` | Paliers de visiteurs : capacité (dernier palier tenu) et point de rupture |
| `spike` | Saut brutal de visiteurs : seulement des refus contrôlés (503, 429), jamais de 500 ni de délai dépassé ; retour à la normale ensuite |
| `soak` | Longue durée : pas de dérive de latence ; la mémoire ne croît plus en seconde moitié (une fuite croît jusqu'au bout, un cache plafonne) |

Un profil s'arrête d'emblée si le serveur ne lit pas la base de mesure : `sudo`
retirait `DATABASE_URL` sur le runner et l'on mesurait une base vide.

Le workflow **Performance** les exécute chaque semaine et à la demande, sous
limites cgroup, et garde les rapports JSON 30 jours. `scripts/loadtest/` (k6)
reste l'outil de campagne de capacité contre un serveur réel.

Mesures sur la machine de développement (serveur à 50 % d'un cœur et 512 Mio,
préparateur à 50 % et 128 Mio, base de 94 000 passages) : capacité de 10
visiteurs très actifs (rechargement toutes les 1 à 4 s), rupture à 20 ; pic de
60 visiteurs : 44 % de refus 503 contrôlés, aucune autre erreur, p95 revenu à
0,2 s juste après ; endurance de 12 minutes : latence stable.

## Sécurité dynamique et statique

- **SAST** : règles bandit de Ruff (`S`) à chaque push ; **CodeQL** (Python,
  JavaScript, requêtes `security-extended`) à chaque push sur master et chaque
  semaine ; `pip-audit` sur les deux fichiers de verrouillage.
- **DAST** : OWASP ZAP (baseline) explore l'image construite en CI ; une alerte
  de risque moyen ou élevé non justifiée dans `scripts/security/zap_verdict.py`
  fait échouer la CI.
- **Image Docker** : Trivy liste les failles connues de l'image (résumé du job
  `image-scan`). Essai sans blocage : le job passe au rouge si une faille critique
  a déjà un correctif, mais la CI et le déploiement continuent. Le CD signe
  l'image publiée avec Cosign, sans clé à conserver ; rien ne refuse encore une
  image non signée. Vérifier une image :
  `cosign verify ghcr.io/hicha-m/track-radio@sha256:… --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity https://github.com/Hicha-m/track-radio/.github/workflows/cd.yml@refs/heads/master`.
- Un test d'intrusion humain reste nécessaire pour ce qu'un outil ne voit pas
  (logique métier, enchaînements) ; les tests `security` en couvrent la base.

## Où chaque couche tourne

| Moment | Ce qui tourne |
| --- | --- |
| Chaque push (CI) | Ruff (dont SAST), contrôles JS, pip-audit, toutes les couches sauf E2E avec couverture ≥ 89 %, migrations aller-retour ; E2E ; image Docker : smoke, ZAP et scan Trivy (sans blocage) |
| Chaque push sur master | CodeQL |
| CD | Déploiement seulement si ce qui s'exécute en production a changé (`scripts/deploy_needed.sh`) ; signature de l'image ; smoke de la production après chaque exécution |
| Chaque heure | **Monitoring** : smoke de la production (classements à jour, collecte active), en pause pendant un déploiement |
| Chaque semaine | **Performance** : charge, stress, pic, endurance sous limites |

## Bonnes pratiques

- Un incident → un test qui échoue avant le correctif, marqué `regression`.
- Vérifier qu'un nouveau test détecte vraiment le défaut (mutation : casser le
  code, le test doit échouer).
- Doublures (mocks, stubs) : `httpx.MockTransport` pour les radios et
  fournisseurs, `monkeypatch` pour les dépendances lentes ; jamais pour ce que
  la couche teste (une base SQLite réelle en intégration, un vrai navigateur en
  E2E).
- Les caches du processus sont vidés entre tests (fixture `client`) : un test
  ne doit jamais dépendre d'un autre.
