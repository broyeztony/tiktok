# Runbook : analyser le canary des Edge protégés avec Athena

> **But :** répondre vite à deux questions du canary. (1) Pourquoi du trafic reste sur les Edge nominaux ? (2) Les 403
> des Edge protégés viennent-ils de vrais spectateurs ou de fraudeurs ? Lecture seule : des `SELECT` Athena, rien d'autre.

Exemple de référence : m6web prod live, analyse du 2026-12-09 (100 % depuis le 2026-12-08 14:34 UTC). Voir aussi
[incident-2026-12-08-m6web-prod-sid-expiry.md](incident-2026-12-08-m6web-prod-sid-expiry.md).

## 0. Le contexte en 3 commandes

```sh
curl -s http://127.0.0.1:7690/api/canary | python3 -m json.tool | less
```

Lisez `latest.judgement.edges` : `requests` et `share` par Edge, protégé et nominal, sur 15 min.

Pour trouver l'heure de chaque palier de poids SR, lisez l'historique du canary :

```sh
python3 -c "
import json
p = None
for l in open('.local/canary/m6web-prod-live.jsonl'):
    d = json.loads(l); w = d.get('sr', {}).get('weights', {})
    k = (w.get('protected-edge-cf-m6web-live'), w.get('edge-cf-m6web-live'))
    if k != p: print(d['at'], k); p = k"
```

Les IDs, hosts et profils AWS sont dans [canary-m6web-prod.env](canary-m6web-prod.env).

## 1. L'outil

[athena-q.sh](athena-q.sh) lance un `SELECT` sur un Edge. Le `@` du SQL devient `project = '<host>' AND (<partition>)`.

```sh
Q=~/Documents/tiktok/docs/rollout/athena-q.sh
NIGHT="year='2026' AND month='12' AND ((day='08' AND hour>='15') OR day='09')"
$Q fastly protected-edge-fastly-m6web.live.6cloud.fr "$NIGHT" "SELECT status, count(*) FROM combined_view WHERE @ GROUP BY 1"
```

- **CloudFront** (`cf`) : base `bedrock_cf_access_logs_db`, eu-west-3. Colonnes `date`, `time`, `uri`, `request_ip` (le
  spectateur), `user_agent` (encodé en URL : `%20`). Pas d'ASN.
- **Fastly** (`fastly`) : base `bedrock_fastly_access_logs_db`, eu-west-1. Colonnes `request_received` (timestamp),
  `url`, `client_ip`, `as_name`, `user_agent`. **Utilisez Fastly pour classer par ASN.**
- Pour une seule IP (tous les Edge, puis ses SID et leur compte) : `docs/rollout/ip-check.sh <ip> [HH:MM:SS]`.
- Une requête sur 38 h d'un Edge prend 30 s à 3 min. `get-query-results` rend 1 000 lignes au plus : agrégez.

## 2. Les pièges (ils ont coûté du temps)

- **Fastly : le SID est visible seulement dans les 403.** Une requête valide est loggée après retrait du SID
  (`/out/v1/...`). Un 403 garde l'URL brute : `/eyJ…<JWT>…/out/v1/...`. **CloudFront garde le SID sur chaque ligne**
  (200 aussi) : décodez-le pour lire le compte (`accountid`, `deviceid`) de tout le trafic protégé.
- **Le JWT est en base64url sans padding.** Ajoutez le padding avant `from_base64url` (voir l'expression `J` plus bas).
- **Comparez un timestamp Fastly avec `TIMESTAMP '2026-12-09 08:00:00'`**, pas avec une chaîne : sinon `TYPE_MISMATCH`.
- **Une IPv6 n'est pas un appareil.** Android change d'adresse temporaire (RFC 4941) pendant la lecture, et la box
  Orange change de préfixe la nuit (vers 02:02). Groupez par /64 pour suivre une session.
- **Une session = une suite de minutes sans trou de plus de 10 min.** Ne prenez pas la première requête de l'IP.
- **Une IP d'hébergeur n'est pas forcément un fraudeur.** WARP (Cloudflare, `2a09:bac3::`) est un VPN grand public.
  `amazon.com inc.` avec `HeadlessChrome` et un SID de 0 h est un test synthétique.

## 3. Question 1 : pourquoi du trafic reste sur les Edge nominaux ?

À 100 %, le SR n'envoie plus personne sur un Edge nominal. Le trafic restant vient donc de deux sources :

- **A. Une session lancée avant le 100 %.** Le player appelle le SR seulement au démarrage, puis garde son host. Une
  TV ou une app qui ne s'arrête jamais reste sur l'Edge nominal, sans limite de temps (pas de SID à expirer).
- **B. Une session lancée après le 100 %.** Elle n'a pas pu recevoir ce host du SR : l'URL est en dur (restream,
  playlist IPTV), ou un player reprend une URL gardée après une pause de plus de 10 min.

La requête qui sépare A et B (Fastly, par IP ; pour CloudFront, voir la variante plus bas) :

```sql
WITH m AS (SELECT client_ip, date_trunc('minute', request_received) mi, arbitrary(<UA>) ua,
                  bool_or(<HOSTING>) hosting, arbitrary(as_name) asn, count(*) n
           FROM combined_view WHERE @ GROUP BY 1, 2),
g AS (SELECT *, date_diff('minute', lag(mi) OVER (PARTITION BY client_ip ORDER BY mi), mi) gap FROM m),
s AS (SELECT client_ip, arbitrary(ua) ua, bool_or(hosting) hosting, arbitrary(asn) asn,
             max(CASE WHEN gap IS NULL OR gap > 10 THEN mi END) start, max(mi) last,
             sum(CASE WHEN mi >= TIMESTAMP '2026-12-09 08:00:00' THEN n ELSE 0 END) n_today
      FROM g GROUP BY 1)
SELECT CASE WHEN start < TIMESTAMP '2026-12-08 14:34:00' THEN 'A before 100%' ELSE 'B after 100%' END origin,
       ua, hosting, count(*) ips, sum(n_today) req, round(avg(date_diff('minute', start, last)) / 60.0, 1) avg_session_h
FROM s WHERE last >= TIMESTAMP '2026-12-09 08:00:00' GROUP BY 1, 2, 3 ORDER BY 5 DESC
```

Partition : prenez au moins 12 h avant le 100 %, par exemple `day IN ('08','09') OR (day='07' AND hour>='20')`.

**Variante CloudFront :** remplacez `client_ip` par la clé /64 ci-dessous, `request_received` par
`CAST(concat(CAST("date" AS varchar), ' ', CAST("time" AS varchar)) AS timestamp)`, et enlevez `as_name`.

```sql
CASE WHEN strpos(request_ip, ':') > 0 THEN array_join(slice(split(request_ip, ':'), 1, 4), ':') || '::/64'
     ELSE request_ip END
```

Pour voir les sessions B une par une, remplacez le `SELECT` final par
`SELECT client_ip, asn, ua, start, last, n_today FROM s WHERE start >= TIMESTAMP '…100 %…' ORDER BY n_today DESC`.

### Le résultat du 2026-12-09 (08:00 → 09:49 UTC, CloudFront nominal, par /64)

| Origine | Client | /64 | Requêtes | Session moyenne |
|---|---|---|---|---|
| A avant 100 % | app M6+ Android | 72 | 549 095 | 36,3 h |
| A avant 100 % | navigateur desktop | 13 | 210 959 | 36,5 h |
| B après 100 % | app M6+ Android | 26 | 94 260 | 5,2 h |
| A avant 100 % | Apple natif + TV | 6 | 58 329 | 37,5 h |
| B après 100 % | navigateur desktop | 26 | 11 442 | 0,3 h |

- **87 % du trafic nominal vient de sessions continues depuis plus de 36 h** (la fenêtre entière). Une app M6+ en
  lecture fait 4 612 req/h (un manifest toutes les 2 s).
- Les navigateurs desktop de type A sont surtout des IPs d'hébergeurs (FDC 50.7.37.10, OVH 141.94.20.144 et
  198.245.58.126, Vultr 192.248.188.10, Datacamp 79.127.196.34) : des relais qui tournent 24 h/24.
- Les sessions B desktop viennent de Côte d'Ivoire, du Gabon, d'Algérie, d'Allemagne et de Scaleway : URL en dur.
- Fastly nominal donne le même résultat : 85 % du trafic vient de sessions A.

**Conclusion :** le trafic nominal ne baissera pas seul. Il s'arrête quand l'appareil arrête la lecture, ou quand
l'Edge nominal refuse le trafic (Edge Token dessus, ou redirection vers le SR).

## 4. Question 2 : les 403 des Edge protégés, fraude ou spectateurs ?

### 4.1 Décoder le SID de chaque 403

```sql
-- J : le payload du SID (Fastly : url ; CloudFront : uri)
json_parse(from_utf8(from_base64url(rpad(split_part(url, '.', 2),
  CAST(ceiling(length(split_part(url, '.', 2)) / 4.0) * 4 AS integer), '='))))
```

```sql
WITH t AS (SELECT client_ip ip, to_unixtime(CAST(request_received AS timestamp)) ts, <J> j
           FROM combined_view WHERE @ AND status = 403 AND url LIKE '/eyJ%')
SELECT CASE WHEN CAST(json_extract_scalar(j, '$.exp') AS bigint) < ts THEN 'expired'
            WHEN json_extract_scalar(j, '$.ip') <> ip THEN 'ip_mismatch' ELSE 'other' END reason,
       count(*) n, count(DISTINCT ip) ips,
       round(avg((ts - CAST(json_extract_scalar(j, '$.iat') AS bigint)) / 3600.0), 1) avg_age_h
FROM t GROUP BY 1 ORDER BY 2 DESC
```

Les claims du SID : `iat`, `exp` (TTL 28 800 s = 8 h), `ip`, `iss`, `scope` (le chemin du manifest, encodé),
`accountid`, `deviceid`. La chaîne : `regexp_extract(url_decode(json_extract_scalar(j, '$.scope')), '6play-[a-z0-9]+')`.

### 4.2 Classer les IPs en 403

```sql
-- <UA> : la famille du client
CASE WHEN user_agent LIKE 'M6+%' THEN 'm6+ app'
     WHEN user_agent LIKE '%AppleCoreMedia%' THEN 'apple native'
     WHEN regexp_like(user_agent, '(?i)smart-?tv|tizen|web0s|webos|netcast|hbbtv|philips|titanos|vidaa|android tv|bravia|crkey|whaletv') THEN 'tv browser'
     WHEN regexp_like(user_agent, '(?i)mobile|android|iphone|ipad') THEN 'mobile browser'
     WHEN regexp_like(user_agent, '(?i)windows|macintosh|x11|linux') THEN 'desktop browser' ELSE 'other' END
-- <HOSTING> : un ASN d'hébergeur ou de VPN (Fastly seulement)
regexp_like(as_name, '(?i)ovh|hetzner|amazon|google|microsoft|digitalocean|vultr|choopa|leaseweb|scaleway|online s.a.s|contabo|m247|datacamp|cdn77|hydra|fdcservers|linode|akamai|oracle|alibaba|tencent|hostinger|ionos|psychz|colocrossing|g-core|gcore|zenlayer|cogent|hosting|server|cloud|datacenter|data center|vpn|proxy')
```

```sql
WITH ip AS (SELECT client_ip, arbitrary(<UA>) ua, bool_or(<HOSTING>) hosting, count_if(status = 403) n403,
                   max(CASE WHEN status = 403 THEN request_received END) last403,
                   max(CASE WHEN status = 200 THEN request_received END) last200
            FROM combined_view WHERE @ GROUP BY 1 HAVING count_if(status = 403) > 0)
SELECT ua, hosting, count(*) ips, sum(n403) n403, count_if(last200 > last403) recovered
FROM ip GROUP BY 1, 2 ORDER BY 4 DESC
```

Ensuite, listez les IPs `hosting = true` avec `n403`, `first`, `last`, les chaînes et l'âge max du SID.

### Le résultat de la nuit du 8 au 9 décembre (15:00 → 09:49 UTC, Fastly protégé)

- **406 430 réponses 403, toutes avec un SID expiré** (âge moyen 14,9 h). Aucun écart d'IP, aucun 403 sans SID.

| Client | Hébergeur | IPs | 403 | Reprise après 403 |
|---|---|---|---|---|
| navigateur TV (Philips, TitanOS…) | non | 125 | 260 553 | 29 |
| navigateur desktop | non | 427 | 133 102 | 71 |
| navigateur desktop | oui | 19 | 10 317 | 8 |
| Apple natif | non | 319 | 1 698 | 34 |
| app M6+ | non | 581 | 635 | 44 |

- **64 % des 403 : des TV résidentielles restées allumées** (le cas d'hier). Une TV refait le manifest toutes les 2 s
  en 403, donc 2 000 403 par TV.
- Les apps natives ont peu de 403 par IP : elles rappellent le SR et repartent avec un nouveau SID.
- **Les IPs d'hébergeurs ne montrent pas de fraude.** Presque toutes s'arrêtent à 8,0 h pile, puis repassent par le
  SR. Une seule anomalie : Datacamp 138.199.14.121, 10 250 403 en 3 min (21:04 → 21:07), puis plus rien.

**Conclusion :** un fraudeur qui contourne le player ne fait pas de 403 sur l'Edge protégé. Il utilise l'Edge nominal,
qui sert sans SID (section 3, sessions B). Pour mesurer la fraude, regardez donc les sessions B des Edge nominaux.

## 5. Pour aller plus loin

- **NPAW** (skill `npaw-analytics`) confirme une IP en 403 : une IP absente de NPAW n'a pas de player M6.
  Exemple : `.local/canary/m6web-prod-protected-fastly-403-ips-20261208-1342-1412-not-in-npaw.tsv`.
- **Le SR ne demande pas de token** (`tokens_mode: disabled`) : n'importe qui peut obtenir un SID. Un relais qui appelle
  le SR toutes les 8 h n'est pas bloqué par le SID.
