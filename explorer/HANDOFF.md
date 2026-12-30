# TikTok Explorer : passation de session

Ce fichier donne le contexte pour continuer le travail sur l'Explorer v2 dans une nouvelle session.
Mis à jour le 2026-12-09 (fusion dans `main`).

## Où est le code

- Dans `~/Documents/tiktok`, branche `main`. La branche `feat/explorer` et son worktree sont fusionnés et supprimés
  (2026-12-09).

## Démarrer

```
tiktok explore --start
```

Ouvrir ensuite http://127.0.0.1:7690. L'Explorer sert aussi `/matrix.html`, `/canary.html` et `/rules.html`.
`tiktok matrix`, `check` et `incident` démarrent un engine privé. Ils utilisent le Tracer de `tiktok trace --start`
(:7691) seulement s'il tourne. Le Tracer est maintenant optionnel : c'est le débogueur pas à pas d'un engine.

## Les décisions de l'utilisateur (2026-12-04)

- **20 profils de base** : 5 tenants (m6web, rtlhu, rtlde, rtlb2b, rtlnl) × live/VoD × staging/prod. Aucun profil
  `-protected`, `+canary` ou `+routed` dans le sélecteur.
- **Une base contient toute l'infrastructure** de son déploiement : edges nominaux, protégés et legacy.
  Techniquement, la paire protégée est un second bundle (`<base>-protected`). `tiktok autoconfig --profile <base>`
  télécharge les deux ensemble.
- **Trois bases n'ont pas d'edge** : `rtlhu-staging-live`, `rtlb2b-prod-live` et `rtlb2b-prod-vod`. Leur SR est
  déployé, mais leurs edges n'ont pas d'enregistrement DNS. Elles sont listées, mais elles ne sont pas exécutables
  (note `base-no-edge`).
- **What-If** = des overrides sur une base :
  - les aspects de la matrice ;
  - le JSON complet du SR ;
  - les tables Fastly et la VCL ;
  - le KVS et la fonction CloudFront ;
  - les secrets, masqués dans l'UI avec un œil (la règle est levée pour l'UI seulement, jamais dans le chat ni
    sur argv) ;
  - les worktrees git ;
  - une version Fastly ;
  - l'état de l'origine.
- **Profil custom** = une base + son What-If, avec un nom, dans `.local/explorer/custom/`. Il n'est jamais listé à
  côté des bases.
- **« Compare »** remplace « before/after » : A et B sont chacun une base ou un profil custom.
- **srtoken** : l'URL est prise telle quelle. Les options `fresh` et forgé (`unknown_key`, `tampered`…) existent.
- **Viewer 2** : il a sa propre IP, `127.0.2.2`. Cet alias loopback existe déjà sur cette machine.
- **La matrice v2** : un vecteur = base (20) · aspects · requête · edge. Pas de traducteur. Les anciens runs sont
  supprimés.

## Les décisions de l'utilisateur (2026-12-07 et 2026-12-08)

- Les règles de sécurité s'exercent seulement sur les edges protégés (4 par client). R-ED-0 est supprimée.
- Les cas multi-fautes n'apportent rien : une seule faute par cas.
- Plan approuvé « 1, 2 puis 3 » :
  1. Les axes : fait (08acc75). `config_from` et `path` sont supprimés, un axe de faute par token.
  2. Les cas viennent des lignes de la table des règles : fait (5eb3717). Un témoin et ses voisins par ligne.
  3. **À faire** : une phase de warm-up construit tous les artefacts, puis un pool d'engines indexé par setup.
     La clé du setup = bundle + wasm SR + patch de config SR + secrets + overrides Fastly. Les groupes tournent en
     parallèle, une trace à la fois par engine.
- **Ensuite** : refaire la page web de la matrice au niveau de l'Explorer. Candidat : une valeur `/csm/` et une
  post-condition viewer 2.

## Architecture

| Fichier | Rôle |
|---|---|
| `tiktok/explorer/core.py` | `run` (une URL sur un setup), `compare` (A/B), `replay` (viewer 2), `vector`, `config` (la config déployée pour l'éditeur), `profiles` (bases, customs, choix). |
| `tiktok/explorer/whatif.py` | Setup → artefacts du moteur et overrides du Tracer. Recettes srtoken. Build du WASM d'un worktree. Version Fastly. `config_view`. |
| `tiktok/explorer/setups.py` | Les profils custom. |
| `tiktok/matrix/engine.py` | `BASES`, `base_info`, `bundle_for`, `Base(..., tracer=, bundle=)`, `overrides_for`, `entry_request`, `plan`. |
| `tiktok/matrix/axes.py` | Les axes v2. |
| `tiktok/ui/server.py` | `srtoken: "asis"`, `origin_fault`, `viewer2_ip` dans `/api/replay`, un pair source par alias. |
| `tiktok/ui/proxylegacy.py` | `VIEWER_ALIASES`, `alias_ready`. |
| `tiktok/autoconfig.py` | `protected_twin` : la paire protégée est téléchargée avec sa base. |

## Limites connues

- **L'horloge est l'horloge réelle** (Viceroy, falco, cf-simulate). Seuls les tokens créés par tiktok se décalent.
- **Le viewer est en FR, AS 3215** (fixture). Pour un test geo, on déplace les listes des edges (aspect `geo`).
- **Pas de rollback** d'une version Lambda@Edge ni d'un stage de fonction CloudFront. Seule une version Fastly est
  possible.
- **Un enfant est rejoué avec son chemin seulement.** Fastly donne 502 sur `/csm/`. Origin Shield n'est pas
  simulé.
- **`pools` et `config_from` ne se combinent pas** (un seul bundle dérivé par Base) : c'est marqué `shortcut` dans
  `tiktok/matrix/engine.py`.

## Règles

- Jamais `terraform apply`. La prod est en lecture seule.
- Dans tiktok : commiter et pousser chaque changement (ici sur `feat/explorer`). Dans stream-router et cdn-video :
  aucun commit sans ordre explicite.
- Un nouveau fait va dans `knowledge/notes.yaml`, une note par fait. Notes de cette session : `explore-base-profile`,
  `explore-srtoken-asis`, `explore-viewer2-alias`, `base-no-edge`.
- Prose en style ASD-STE100.
