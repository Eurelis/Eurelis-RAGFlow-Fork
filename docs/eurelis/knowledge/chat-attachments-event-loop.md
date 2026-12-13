---
title: "Pièces jointes du chat : lecture hors de la boucle asyncio"
type: knowledge
status: reference
date: 2026-12-13
---

# Pièces jointes du chat : lecture hors de la boucle asyncio

Depuis `v0.26.3-eurelis.18` (AILAB-57), `async_chat` et `async_chat_solo` lisent les pièces jointes
d'un message dans le pool de threads (`read_message_files`, `api/db/services/dialog_service.py`).
Avant, la lecture se faisait dans le thread de la boucle asyncio du serveur et figeait toute
l'instance.

> **En bref.** Dans une coroutine de `ragflow_server`, tout travail synchrone un peu long (stockage
> objet, parsing, rendu d'images, requêtes lourdes) passe par `await thread_pool_exec(...)`.
> Sinon, le serveur ne répond plus à personne, la sonde de vie échoue et Kubernetes tue le conteneur.

---

## 1. Symptôme (prod Synerga et Diligentia, du 17/11 au 09/12/2026)

| Observation | Valeur |
| --- | --- |
| Déclencheur | envoi de pièces jointes à un assistant (PDF, classeurs Excel) |
| `ragflow_server` (:9380) | plus aucun log, `/api/v1/system/ping` sans réponse |
| Serveur admin (:9381) | répond toujours (autre processus) |
| Sonde de vie du chart | `httpGet` ping, 30 s × 3 : conteneur tué au bout d'environ 2 min |
| Effet | 502 pour tous les utilisateurs de l'instance pendant le blocage et le redémarrage |
| Mémoire | normale (5 à 6 Go sur 12) : ce n'est pas un OOM, raison Kubernetes « Error » |
| Fréquence | environ 23 redémarrages (instance mutualisée) et 9 (Diligentia) en 3 semaines |

Le Shield renvoie toutes les pièces jointes de la session à chaque tour (AILAB-41) : plus la
conversation avance, plus la lecture est longue. Exemple du 09/12 : 13 déclarations de TVA à
environ 8,5 s chacune, soit près de 2 min de blocage.

## 2. Cause

`split_file_attachments` → `FileService.get_files` → `eurelis_scanned_pdf.read_attachments` est
entièrement synchrone : `FileService.get_blob` (stockage objet), parsing (`FileService.parse`),
analyse et rendu des pages scannées (AILAB-52), puis `fut.result()` sur un `ThreadPoolExecutor`
interne. Appelée directement dans `async_chat`, la chaîne occupait le thread de la boucle : Quart ne
servait plus aucune autre requête.

## 3. Correctif

| Chemin | Avant | Après |
| --- | --- | --- |
| Assistant avec base (`async_chat`) | `split_file_attachments` dans la boucle | `await read_message_files(...)` |
| Assistant sans base (`async_chat_solo`) | idem | idem |
| Agent (`Canvas.get_files_async`) | déjà dans `self._thread_pool` | inchangé |
| Composant `UserFillUp` | `_invoke` déjà exécuté par `thread_pool_exec` | inchangé |

`read_message_files` exécute dans le pool la détection du modèle multimodal (`model_reads_images`) et
la lecture. Le contenu envoyé au modèle est identique.

La tokenisation du texte des pièces jointes passe aussi par le pool : `message_fit_in` dans
`async_chat`, le comptage de `prompt_tokens` dans `async_chat_solo` (qui ne tronque pas). Sur 4,5 Mo
de texte, `message_fit_in` prend 1,8 s en natif et environ 3 s sous émulation amd64 : dans la boucle,
c'était un dernier blocage de quelques secondes.

## 4. Comptage des tokens de `async_chat_solo`

Corrigé au passage. Le dernier message devenu multimodal (pages scannées en images) est une liste :
il sortait de `prompt_tokens`, et les rapports de consommation sous-estimaient ces requêtes depuis
`eurelis.17`. Désormais (`eurelis_usage_log.chat_call_usage`) :

1. l'usage renvoyé par le fournisseur (`mdl.last_usage`) s'il est cohérent
   (`prompt + completion == total > 0`) : il compte aussi les images et le prompt système ;
2. sinon, le texte des messages compté avant le passage en multimodal.

`async_chat` (assistant avec base) comptait déjà le texte via `message_fit_in`, avant la conversion.

## 5. Limites connues

- La lecture reste refaite à chaque tour (le Shield renvoie toutes les pièces jointes). Un cache par
  fichier (texte extrait et plan des pages scannées, dans Redis avec une durée de vie) éviterait ce
  travail : non fait, estimé à 1 j à 1,5 j.
- Le parsing en Python garde le GIL par intervalles : la boucle reste disponible, mais un peu plus
  lente pendant une lecture lourde.

## 6. Tests

- `test/eurelis/unit/test_chat_attachments_off_loop.py` : une tâche concurrente continue de tourner
  pendant une lecture lente simulée, dans `async_chat_solo` (stream ou non) et `async_chat` ;
  comptage des tokens (usage fournisseur, repli sur le texte).
- `test/eurelis/eurelis_fixes/test_chat_attachments_server_responsive_e2e.py` (p1) : 6 PDF texte de
  150 pages envoyés au chat de référence ; pendant leur lecture (45 à 55 s), `/system/ping` répond en
  moins de 3 s et une autre conversation en moins de 10 s. Mesures : sans le correctif, l'autre
  conversation attend 44 s ; avec, le ping reste sous 0,4 s et l'autre conversation sous 4 s (sa
  requête partage le GIL avec le parsing, sous émulation amd64).

## 7. Diagnostic si le symptôme revient

- `ragflow_server` muet et ping sans réponse alors que l'admin (:9381) répond : boucle bloquée, pas
  un crash.
- Chercher l'appel synchrone dans la coroutine en cours au moment du blocage (dernière ligne de log
  avant le silence), puis le passer par `thread_pool_exec`.
