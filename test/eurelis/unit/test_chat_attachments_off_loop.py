# Eurelis — non-régression AILAB-57 : la lecture des pièces jointes d'un chat ne bloque plus la boucle asyncio du serveur.
# Fichier propre au fork Eurelis, absent de l'upstream RAGFlow.
#
# Prod Synerga et Diligentia, du 17/11 au 09/12 : `async_chat` et `async_chat_solo` lisaient les pièces
# jointes (stockage objet, parsing des PDF, rendu des pages scannées) dans le thread de la boucle
# d'événements. Pendant la lecture, ragflow_server ne répondait plus à rien, pas même à
# /api/v1/system/ping ; la sonde de vie tuait le conteneur au bout d'environ 2 min (502 pour tous).
# La lecture passe désormais par `read_message_files`, exécutée dans le pool de threads.
#
# Au passage : dans `async_chat_solo`, le dernier message devenu multimodal (pages scannées en
# images) sortait du comptage `prompt_tokens`, et les rapports de consommation sous-estimaient ces
# requêtes. L'usage du fournisseur est pris quand il est cohérent, sinon le texte est compté avant
# le passage en multimodal.
#
# Tout est simulé (modèles, stockage, parsing) : aucune stack, aucun appel réseau.

import asyncio
import time
from types import SimpleNamespace

import pytest

from api.db.services import dialog_service as ds
from api.db.services.file_service import FileService

READ_SECONDS = 0.6
TICK = 0.02
ATTACHMENT_TEXT = "\n -----------------\nFile: tva.pdf\nContent as following: \n" + "Déclaration de TVA, montant dû 12 345 €. " * 40
SCAN_URI = "data:image/jpeg;base64," + "A" * 4000
CHAT_CONFIG = {"model_type": "chat", "llm_name": "eu.anthropic.claude-opus-4-8", "llm_factory": "Bedrock"}


class _Stop(Exception):
    """Interrompt `async_chat` juste après la lecture des pièces jointes."""


class FakeBundle:
    def __init__(self, last_usage=None):
        self.model_config = CHAT_CONFIG
        self.mdl = SimpleNamespace(last_usage=last_usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        self.history = None

    async def async_chat(self, system, history, gen_conf, **kwargs):
        self.history = history
        return "Réponse."

    async def async_chat_streamly_delta(self, system, history, gen_conf, **kwargs):
        self.history = history
        yield "Réponse."


@pytest.fixture
def slow_files(monkeypatch):
    """`FileService.get_files` lent et synchrone, comme la lecture réelle (S3 + parsing)."""
    calls = []

    def get_files(files, raw=False, layout_recognize=None, vision=True):
        calls.append(vision)
        time.sleep(READ_SECONDS)
        entries = [ATTACHMENT_TEXT, SCAN_URI]
        if raw:
            return [ATTACHMENT_TEXT], [b"jpeg"]
        return entries

    monkeypatch.setattr(FileService, "get_files", staticmethod(get_files))
    monkeypatch.setattr(ds, "model_reads_images", lambda tenant_id, llm_id: True)
    return calls


@pytest.fixture
def bundle(monkeypatch):
    fake = FakeBundle()
    monkeypatch.setattr(ds, "get_model_type_by_name", lambda tenant_id, llm_id: ["chat"])
    monkeypatch.setattr(ds, "get_model_config_from_provider_instance", lambda tenant_id, llm_type, llm_id: dict(CHAT_CONFIG))
    monkeypatch.setattr(ds, "LLMBundle", lambda *args, **kwargs: fake)
    return fake


def _dialog(kb_ids=()):
    return SimpleNamespace(tenant_id="tenant", llm_id="eu.anthropic.claude-opus-4-8@Bedrock", kb_ids=list(kb_ids), prompt_config={"system": ""}, llm_setting={})


def _messages():
    return [{"role": "user", "content": "Résume ces déclarations.", "files": [{"id": "f1", "name": "tva.pdf"}]}]


async def _ticks_during(coro) -> tuple[int, object]:
    """Compte les tours de boucle obtenus par une autre tâche pendant `coro` (un ping, une autre conversation)."""
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(TICK)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        result = await coro
    finally:
        done.set()
        await task
    return ticks, result


async def _collect(gen) -> list:
    return [ans async for ans in gen]


@pytest.mark.parametrize("stream", [False, True])
def test_chat_solo_does_not_block_the_event_loop(slow_files, bundle, stream):
    ticks, answers = asyncio.run(_ticks_during(_collect(ds.async_chat_solo(_dialog(), _messages(), stream=stream))))
    # Boucle libre : un tour toutes les 20 ms pendant 0,6 s de lecture. Boucle bloquée : 1 ou 2 tours.
    assert ticks >= (READ_SECONDS / TICK) / 2, f"boucle bloquée pendant la lecture : {ticks} tours"
    assert answers[-1]["answer"] == "Réponse."
    assert slow_files == [True]


def test_chat_with_knowledge_base_does_not_block_the_event_loop(slow_files, bundle, monkeypatch):
    monkeypatch.setattr(ds.TenantLangfuseService, "filter_by_tenant", lambda tenant_id: None)
    monkeypatch.setattr(ds, "get_models", lambda dialog, **kwargs: ([], None, None, bundle, None))

    def stop(*args, **kwargs):
        raise _Stop

    monkeypatch.setattr(ds, "_resolve_reference_metadata", stop)

    async def run():
        with pytest.raises(_Stop):
            await _collect(ds.async_chat(_dialog(kb_ids=["kb"]), _messages(), stream=False))

    ticks, _ = asyncio.run(_ticks_during(run()))
    assert ticks >= (READ_SECONDS / TICK) / 2, f"boucle bloquée pendant la lecture : {ticks} tours"
    assert slow_files == [True]


def test_read_message_files_image2text_returns_raw_images(slow_files):
    config = {"model_type": "image2text", "llm_name": "qwen-vl", "llm_factory": "Tongyi-Qianwen"}
    texts, images, image_files = asyncio.run(ds.read_message_files(_dialog(), [{"id": "f1"}], config))
    assert texts == [ATTACHMENT_TEXT] and images == [] and image_files == [b"jpeg"]


@pytest.mark.parametrize("stream", [False, True])
def test_multimodal_message_keeps_its_text_in_prompt_tokens(slow_files, bundle, stream):
    """Sans usage du fournisseur, le texte du message et des pièces jointes reste compté."""
    answers = asyncio.run(_collect(ds.async_chat_solo(_dialog(), _messages(), stream=stream)))
    usage = answers[-1]["usage"]
    assert isinstance(bundle.history[-1]["content"], list), "le dernier message doit être multimodal"
    expected = ds.num_tokens_from_string("Résume ces déclarations." + ATTACHMENT_TEXT)
    assert usage["prompt_tokens"] == expected > 100
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


def test_provider_usage_is_preferred(slow_files, bundle):
    """L'usage renvoyé par le fournisseur compte aussi les images et le prompt système."""
    bundle.mdl.last_usage = {"prompt_tokens": 3210, "completion_tokens": 12, "total_tokens": 3222}
    usage = asyncio.run(_collect(ds.async_chat_solo(_dialog(), _messages(), stream=False)))[-1]["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]) == (3210, 12, 3222)


def test_inconsistent_provider_usage_is_ignored(slow_files, bundle):
    bundle.mdl.last_usage = {"prompt_tokens": 3210, "completion_tokens": 12, "total_tokens": 99}
    usage = asyncio.run(_collect(ds.async_chat_solo(_dialog(), _messages(), stream=False)))[-1]["usage"]
    assert usage["prompt_tokens"] == ds.num_tokens_from_string("Résume ces déclarations." + ATTACHMENT_TEXT)


def test_chat_solo_token_count_does_not_block_the_event_loop(bundle, monkeypatch):
    """Le comptage porte sur tout le texte des pièces jointes (plusieurs Mo en prod) : hors de la boucle aussi."""
    monkeypatch.setattr(FileService, "get_files", staticmethod(lambda files, raw=False, layout_recognize=None, vision=True: [ATTACHMENT_TEXT]))
    monkeypatch.setattr(ds, "model_reads_images", lambda tenant_id, llm_id: True)
    real_count = ds.num_tokens_from_string

    def slow_count(text):
        if len(text) > 1000:  # le prompt avec pièces jointes, pas la réponse
            time.sleep(READ_SECONDS)
        return real_count(text)

    monkeypatch.setattr(ds, "num_tokens_from_string", slow_count)
    ticks, answers = asyncio.run(_ticks_during(_collect(ds.async_chat_solo(_dialog(), _messages(), stream=False))))
    assert ticks >= (READ_SECONDS / TICK) / 2, f"boucle bloquée pendant le comptage des tokens : {ticks} tours"
    assert answers[-1]["usage"]["prompt_tokens"] == real_count("Résume ces déclarations." + ATTACHMENT_TEXT)
