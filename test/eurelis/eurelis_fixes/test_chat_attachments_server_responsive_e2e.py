# Eurelis — P1 (AILAB-57) : le serveur reste disponible pendant la lecture des pièces jointes d'une conversation.
# Fichier propre au fork Eurelis, absent de l'upstream RAGFlow.
#
# Régression gardée (prod Synerga et Diligentia, 17/11 → 09/12) : `async_chat` lisait les pièces
# jointes dans le thread de la boucle asyncio. Pendant la lecture, ragflow_server ne répondait plus,
# même à /api/v1/system/ping ; la sonde de vie tuait le conteneur (502 pour tous les utilisateurs).
#
# Le test envoie au chat de référence plusieurs PDF texte denses (synthétiques) et, pendant que la
# complétion lit ces pièces jointes, interroge /system/ping et la liste des sessions d'une autre
# conversation. Ces requêtes doivent répondre en quelques secondes au plus, alors que la lecture
# dure bien plus longtemps.

import threading
import time

import httpx
import pytest

from configs import HOST_ADDRESS, HTTP_TIMEOUT, VERSION
from libs.pdf_fixtures import dense_text_pdf

pytestmark = [pytest.mark.p1]

PDF_COUNT = 6
PDF_PAGES = 150
# La lecture doit durer au moins ça pour que le test ait un sens (sinon les PDF sont trop légers).
MIN_READ_SECONDS = 8
# Latence maximale tolérée pendant la lecture (sans le correctif : 40 s et plus ; sonde de vie : 30 s × 3).
# - ping : mesure la boucle asyncio elle-même.
# - autre conversation : sa requête base de données passe par le pool de threads et partage le GIL avec
#   le parsing des PDF ; sous émulation amd64, elle prend jusqu'à 3 s sans que la boucle soit bloquée.
MAX_LATENCY_SECONDS = {"ping": 3, "autre conversation": 10}
POLL_INTERVAL = 0.25


@pytest.fixture(scope="module")
def client(token):
    with httpx.Client(base_url=HOST_ADDRESS, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT) as c:
        yield c


@pytest.fixture(scope="module")
def attachments(client):
    """Pièces jointes de conversation (POST /documents/upload, comme le Shield)."""
    records = []
    stamp = str(time.time_ns())
    for i in range(PDF_COUNT):
        pdf = dense_text_pdf(PDF_PAGES, tag=f"{stamp}-{i}")
        r = client.post(f"/api/{VERSION}/documents/upload", files={"file": (f"tva-{i}.pdf", pdf, "application/pdf")})
        assert r.status_code == 200 and r.json().get("code") == 0, r.text
        records.append(r.json()["data"])
    return records


@pytest.fixture
def sessions(client, ref_chat_id):
    ids = []
    for name in ("pj-lourdes", "autre-conversation"):
        r = client.post(f"/api/{VERSION}/chats/{ref_chat_id}/sessions", json={"name": name})
        ids.append(r.json()["data"]["id"])
    yield ids
    client.request("DELETE", f"/api/{VERSION}/chats/{ref_chat_id}/sessions", json={"ids": ids})


def _first_frame(token, chat_id, session_id, files, result):
    """Lance la complétion et note l'arrivée de la première frame (lecture des PJ terminée)."""
    payload = {"question": "Fais la synthèse de ces déclarations de TVA.", "stream": True, "session_id": session_id, "files": files}
    start = time.monotonic()
    try:
        with (
            httpx.Client(base_url=HOST_ADDRESS, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT) as c,
            c.stream("POST", f"/api/{VERSION}/chats/{chat_id}/completions", json=payload) as r,
        ):
            for line in r.iter_lines():
                if line.startswith("data:"):
                    result["first_frame"] = time.monotonic() - start
                    result["line"] = line[:300]
                    break
    except Exception as e:  # noqa: BLE001 — remonté par l'assertion du test
        result["error"] = repr(e)
    finally:
        result.setdefault("first_frame", time.monotonic() - start)


def test_server_answers_while_attachments_are_read(client, token, ref_chat_id, attachments, sessions):
    heavy_session, other_session = sessions
    result = {}
    worker = threading.Thread(target=_first_frame, args=(token, ref_chat_id, heavy_session, attachments, result))
    worker.start()

    probes = [
        ("ping", "/api/v1/system/ping"),
        ("autre conversation", f"/api/{VERSION}/chats/{ref_chat_id}/sessions/{other_session}"),
    ]
    latencies = {name: [] for name, _ in probes}
    i = 0
    while worker.is_alive():
        name, path = probes[i % len(probes)]
        i += 1
        t0 = time.monotonic()
        try:
            r = client.get(path, timeout=60)
            ok = r.status_code == 200
        except httpx.TimeoutException:
            ok = False
        latencies[name].append((time.monotonic() - t0, ok))
        time.sleep(POLL_INTERVAL)
    worker.join()

    summary = ", ".join(f"{name} : {len(v)} requêtes, max {max((d for d, _ in v), default=0):.2f} s" for name, v in latencies.items())
    print(f"\nlecture jusqu'à la 1re frame : {result['first_frame']:.1f} s ; {summary}")
    assert "error" not in result, result
    assert result["first_frame"] >= MIN_READ_SECONDS, f"lecture trop courte ({result['first_frame']:.1f} s) : PDF trop légers pour ce test, augmenter PDF_PAGES"
    for name, samples in latencies.items():
        assert samples, f"aucune requête « {name} » pendant la lecture"
        worst = max(s for s, _ in samples)
        assert all(ok for _, ok in samples), f"« {name} » en échec pendant la lecture : {samples}"
        assert worst <= MAX_LATENCY_SECONDS[name], f"« {name} » a attendu {worst:.1f} s pendant la lecture des pièces jointes ({result['first_frame']:.1f} s) : boucle asyncio bloquée"
