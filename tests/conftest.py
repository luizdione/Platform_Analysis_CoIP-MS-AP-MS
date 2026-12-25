#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixtures comuns dos testes.

`cpu_fingido` existe porque dois testes afirmavam `device == "cpu"` com o comentario
"sem GPU no CI": numa maquina COM placa eles falhavam sem haver defeito nenhum no codigo.
Agora a sonda e injetada, e o teste passa a verificar o que importa -- que a saude e o
manifesto relatam o device que a sonda decidiu -- em qualquer maquina.
"""
import pytest

from bonder.gpu import detect


@pytest.fixture
def cpu_fingido(monkeypatch):
    decisao = detect.DeviceDecision("cpu", "float32", "fingido no teste")
    monkeypatch.setattr(detect, "_CACHE", None)
    monkeypatch.setattr(detect, "probe", lambda *a, **k: decisao)
    yield decisao
    monkeypatch.setattr(detect, "_CACHE", None)
