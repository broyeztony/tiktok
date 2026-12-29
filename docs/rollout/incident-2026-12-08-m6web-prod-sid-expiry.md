# Incident 2026-12-08 : hausse des 403 sur les Edge protégés m6web (prod)

> **En bref :** de vrais spectateurs ont reçu des 403 car leur SID a expiré après 8 h. Ce n'est pas une attaque.
> Edge Token est à `false` depuis 07:13 UTC. Correction proposée : passer le TTL du SID à 24 h.

## Les faits (03:00 → 07:13 UTC, soit 04:00 → 08:13 Paris)

| | CloudFront protégé | Fastly protégé |
|---|---|---|
| Réponses 403 | 68 595 (0,9 % des requêtes) | 101 574 (1,2 % des requêtes) |
| IP touchées | 829 sur ~2 090 | 800 sur ~2 160 |

- **La cause :** le SID vaut 8 h (`ttl` 28 800 s), et le player garde le même SID toute la session. Une lecture lancée à 21 h Paris expire à 05 h. Plus de 99 % des 403 ont un SID expiré.
- **Qui est touché :** 1 629 IP. Sur CloudFront, 429 sessions lisaient encore à l'expiration (TV, navigateurs, apps) et 387 reprenaient après une veille. Seulement 39 IP, surtout des Smart TV qui redemandent le manifest toutes les 2 s, font 96 % des 403.
- **Pourquoi c'est légitime :** chaque SID a une seule IP, sur un réseau résidentiel français (Orange, Bouygues, SFR, Free), avec des POP à Paris (82 %) et Marseille (16 %). Les sessions ont téléchargé des milliers de segments et ont commencé en prime time.

## Solution proposée : TTL du SID à 24 h

- **Le changement :** dans la config du SR, `sid-protected.ttl` passe de `28800` à `86400`. Il n'y a pas de code à écrire, ni de changement dans les players.
- **L'effet sur cette nuit :** tous les SID en 403 avaient été signés le 7 décembre après 12:00 UTC, donc ils avaient moins de 19,2 h. Avec 24 h, aucun de ces 403 n'aurait eu lieu, ni pour les TV allumées toute la nuit, ni pour les reprises après une veille.
- **Ce qui reste :** une lecture de plus de 24 h s'arrête encore (par exemple un écran allumé en continu dans un commerce). Une app qui reprend le lendemain reçoit un 403 et doit relancer la lecture.
- **Le coût en sécurité :** une URL avec SID partagée hors du foyer reste utilisable 24 h au lieu de 8 h, car les Edge ne lient pas le SID à l'IP. Les bans (token, compte, appareil, IP) restent vérifiés à chaque requête : un SID partagé peut être bloqué avant son expiration.

**Si les sessions de plus de 24 h deviennent un problème :** l'Edge peut renvoyer le player au Stream Router quand le SID expire bientôt. L'Edge répond `302` sur le manifest, le SR vérifie l'ancien SID et en signe un nouveau, puis le player suit la redirection. Il faut alors changer le SR (accepter un SID à la place du srtoken) et les deux Edge, puis tester chaque player. Avant ce test, on ne sait pas si chaque player garde l'URL finale après un 302.

*Méthode : logs d'accès CloudFront et Fastly (Athena), claims `iat`/`exp` du SID décodées. Une IP n'est pas exactement un utilisateur (IP partagée, CGNAT). Les nombres de spectateurs sont approchés (`approx_distinct`).*
