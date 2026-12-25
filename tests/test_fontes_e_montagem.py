#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""O que a auditoria de 2026-12-25 encontrou: fonte movel e montagem do compose.

Tres defeitos nasceram de detalhes que nenhum teste olhava: o compose mora em docker/, entao
`./inputs` apontava para `docker/inputs`; o contentor nao recebia BONDER_INPUTS_DIR, e o painel
listava `/app/inputs`; e o sha fixo de uma URL que serve sempre a release corrente impedia
qualquer instalacao nova de sincronizar o proteoma.
"""
from pathlib import Path

import yaml

from bonder.config import PROJECT_ROOT
from bonder.db.downloader import Downloader, sha256_of

COMPOSE = PROJECT_ROOT / "docker" / "docker-compose.yml"


def _compose():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_montagem_aponta_para_a_raiz_do_repositorio():
    # o arquivo esta em docker/, logo a origem precisa subir um nivel para achar inputs/ e vendor/
    for nome, servico in _compose()["services"].items():
        for v in servico.get("volumes", []) or []:
            if not isinstance(v, str) or ":" not in v:
                continue
            origem = v.split(":")[0]
            if origem.startswith("./"):
                raise AssertionError(
                    "%s monta %r: relativo a docker/, nao a raiz do repositorio" % (nome, v)
                )
            if origem.startswith("../"):
                assert (COMPOSE.parent / origem).resolve().is_relative_to(PROJECT_ROOT.resolve())


def test_alvo_do_volume_bate_com_a_variavel_lida_pelo_painel():
    # se o alvo e /inputs mas a variavel nao existe, o seletor de arquivos fica vazio
    alvos = set()
    for servico in _compose()["services"].values():
        for v in servico.get("volumes", []) or []:
            if isinstance(v, str) and v.endswith(":/inputs"):
                alvos.add("/inputs")
    assert alvos == {"/inputs"}, "o compose deixou de montar /inputs"
    for df in ("Dockerfile.analysis", "Dockerfile.gpu"):
        texto = (PROJECT_ROOT / "docker" / df).read_text(encoding="utf-8")
        assert "BONDER_INPUTS_DIR=/inputs" in texto, df


def test_porta_do_painel_so_no_loopback():
    # o painel nao tem autenticacao e aceita qualquer caminho do contentor
    for nome, servico in _compose()["services"].items():
        for porta in servico.get("ports", []) or []:
            assert str(porta).startswith("127.0.0.1:"), "%s publica %s em toda interface" % (nome, porta)


def test_fonte_movel_nao_reprova_por_checksum(tmp_path):
    # o stream do UniProt entrega a release de hoje; o sha guardado descreve a da analise
    dl = Downloader(tmp_path)
    alvo = tmp_path / "uniprot" / "mouse.fasta"
    alvo.parent.mkdir(parents=True)
    alvo.write_text(">P02340 exemplo\nMEEP\n", encoding="utf-8")
    sha_errado = "0" * 64

    try:
        dl.fetch("uniprot_fasta", "https://exemplo.invalido/stream", "uniprot/mouse.fasta",
                 expected_sha256=sha_errado)
    except ValueError as e:
        assert "Checksum divergente" in str(e)
    else:
        raise AssertionError("fonte fixa deveria reprovar o checksum divergente")

    p = dl.fetch("uniprot_fasta", "https://exemplo.invalido/stream", "uniprot/mouse.fasta",
                 expected_sha256=sha_errado, moving_source=True)
    assert p == alvo
    assert dl.registry["uniprot_fasta"]["sha256"] == sha256_of(alvo)


def test_uniprot_declarado_como_fonte_movel():
    cfg = yaml.safe_load((PROJECT_ROOT / "config" / "databases.yaml").read_text(encoding="utf-8"))
    uni = cfg["sources"]["uniprot_mouse"]
    assert uni.get("moving_source") is True
    assert "stream" in uni["fasta_url"], "se a URL deixar de ser stream, revise moving_source"
