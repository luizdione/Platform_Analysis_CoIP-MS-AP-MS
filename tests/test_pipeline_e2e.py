#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Integracao ponta-a-ponta do pipeline em CPU (SAINT/R ausentes -> pulados)."""
import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from bonder.config import load_config, PROJECT_ROOT


def _write_maxquant_full(path):
    # colunas casam com samples.yaml (NCAP_IP_1..3, NCAP_CTRL_1..3)
    cols = {
        "Majority protein IDs": ["P02340", "NCAP_SARS2", "P12345", "Q8R1", "CON__P00761"],
        "Gene names": ["Trp53", "NCAP", "Prey1", "Prey2", "Trypsin"],
        "Peptides": ["8", "12", "5", "6", "3"],
        "Razor + unique peptides": ["6", "10", "4", "5", "2"],
        "Reverse": ["", "", "", "", ""],
        "Potential contaminant": ["", "", "", "", "+"],
    }
    for s, base in [("NCAP_IP_1", 5000), ("NCAP_IP_2", 5200), ("NCAP_IP_3", 4800)]:
        cols["LFQ intensity %s" % s] = [str(base + 100), str(base * 10), str(base), str(base // 2), "300"]
    for s in ["NCAP_CTRL_1", "NCAP_CTRL_2", "NCAP_CTRL_3"]:
        cols["LFQ intensity %s" % s] = ["0", "50", "700", "0", "320"]
    pd.DataFrame(cols).to_csv(path, sep="\t", index=False)


def test_pipeline_end_to_end(tmp_path, monkeypatch, cpu_fingido):
    monkeypatch.setenv("BONDER_CONFIG_DIR", str(PROJECT_ROOT / "config"))
    monkeypatch.setenv("BONDER_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("BONDER_DATA_ROOT", str(tmp_path / "data"))
    cfg = load_config()

    mq = tmp_path / "proteinGroups.txt"
    _write_maxquant_full(mq)

    from bonder.pipeline import run_pipeline
    contrast = next(c for c in cfg.contrasts() if c["name"] == "NCAP_vs_CTRL")
    run_dir = run_pipeline(mq, contrast, "test_run", cfg=cfg)

    run_dir = Path(run_dir)
    for artifact in ("interactors.tsv", "manifest.json", "qc.json", "network.json", "results.json"):
        assert (run_dir / artifact).exists(), "faltou %s" % artifact
    # SAINT/DEP inputs sempre gerados mesmo sem os binarios
    assert (run_dir / "saint" / "interaction.txt").exists()
    assert (run_dir / "dep" / "data.tsv").exists()

    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["provenance"]["engine"] == "maxquant"
    assert manifest["device"]["device"] == cpu_fingido.device  # o manifesto repete a sonda
    assert manifest["status"] == "completed" and manifest["finished_at"]
    entrada = manifest["input_files"]["search_output"]
    assert entrada["sha256"] == hashlib.sha256(mq.read_bytes()).hexdigest()
    assert entrada["bytes"] == mq.stat().st_size
    assert manifest["input_files"]["report_tsv"] is None
    assert manifest["parameters"]["dep"] == {"alpha": 0.05, "lfc": 1.0}
    steps = {s["step"]: s["status"] for s in manifest["steps"]}
    assert steps["saint"] in ("pulado", "erro")  # binario ausente
    assert steps["dep"] in ("pulado", "erro")     # Rscript ausente
    assert steps["ingest"] == "ok"

    table = pd.read_csv(run_dir / "interactors.tsv", sep="\t")
    # isca exogena e contaminante nao entram como candidatos
    assert "NCAP_SARS2" not in set(table["prey"])
    assert "P00761" not in set(table["prey"])
    # prey real presente
    assert "P12345" in set(table["prey"])


def _ambiente(tmp_path, monkeypatch):
    monkeypatch.setenv("BONDER_CONFIG_DIR", str(PROJECT_ROOT / "config"))
    monkeypatch.setenv("BONDER_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("BONDER_DATA_ROOT", str(tmp_path / "data"))
    cfg = load_config()
    mq = tmp_path / "proteinGroups.txt"
    _write_maxquant_full(mq)
    return cfg, mq, next(c for c in cfg.contrasts() if c["name"] == "NCAP_vs_CTRL")


def test_corrida_que_cai_no_meio_deixa_manifesto(tmp_path, monkeypatch, cpu_fingido):
    cfg, mq, contrast = _ambiente(tmp_path, monkeypatch)
    from bonder.pipeline import orchestrator

    def quebra(*a, **k):
        raise RuntimeError("montagem quebrou")

    monkeypatch.setattr(orchestrator.report, "assemble_interactors", quebra)
    with pytest.raises(RuntimeError, match="montagem quebrou"):
        orchestrator.run_pipeline(mq, contrast, "caiu", cfg=cfg)

    manifest = json.loads((cfg.run_path("caiu") / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert manifest["error"] == "RuntimeError: montagem quebrou"
    assert manifest["input_files"]["search_output"]["sha256"]
    assert manifest["provenance"]["engine"] == "maxquant"
    feitos = [s["step"] for s in manifest["steps"]]
    assert feitos[0] == "ingest" and "assemble" not in feitos


def test_limiares_gravados_sao_os_que_o_dep_recebe(tmp_path, monkeypatch, cpu_fingido):
    cfg, mq, contrast = _ambiente(tmp_path, monkeypatch)
    from bonder.pipeline import orchestrator
    from bonder.stats import runner
    recebido = {}

    def run_dep_falso(inputs, out_dir, **kw):
        recebido.update(kw)
        raise RuntimeError("sem R neste teste")

    monkeypatch.setattr(orchestrator, "_tool_available", lambda nome: nome == "Rscript")
    monkeypatch.setattr(orchestrator, "DEP_ALPHA", 0.01)
    monkeypatch.setattr(orchestrator, "DEP_LFC", 2.0)
    monkeypatch.setattr(runner, "run_dep", run_dep_falso)
    run_dir = orchestrator.run_pipeline(mq, contrast, "limiares", cfg=cfg)

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert recebido == manifest["parameters"]["dep"] == {"alpha": 0.01, "lfc": 2.0}
