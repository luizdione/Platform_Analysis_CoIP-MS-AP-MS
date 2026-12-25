#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orchestrator.py - unico coordenador cross-layer do bonder.

Fluxo por contraste (isca vs controle):
  1. ingesta        io.load_search_output -> MSDataset (detecta motor/aquisicao)
  2. QC             stats.qc.qc_summary
  3. limpeza        remove decoys/contaminantes (preserva iscas)
  4. especificidade scoring.SAINT (e MiST p/ isca viral) - se binario disponivel
  5. quantitativo   stats DEP/limma (R) - se Rscript disponivel
  6. background     CRAPome interno (controles do usuario)
  7. montagem       report.assemble_interactors (ranqueia por BFDR/FDR)
  8. anotacao+rede  annotate + network
  9. saidas         TSV, volcano, graphml/cytoscape json, results.json
 10. manifesto      manifest.json (versoes, ferramentas, device, checksums,
                    limiares); existe desde o inicio, com status running/completed/failed

Etapas cujas ferramentas externas faltam (SAINT/R/GPU) sao PULADAS com registro
explicito no manifesto - o pipeline nunca finge cobertura que nao teve.
"""
from __future__ import annotations

import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from bonder import __version__
from bonder.config import BonderConfig, load_config
from bonder.io import load_search_output
from bonder.stats import qc
from bonder.db import crapome
from bonder.db.downloader import sha256_of
from bonder.db.uniprot import MouseReference
from bonder.pipeline import report


# Limiares do DEP/limma. Ficam aqui, e nao nos defaults de run_dep, para que o valor
# usado, o desenhado no volcano e o gravado no manifesto sejam sempre o mesmo.
DEP_ALPHA = 0.05
DEP_LFC = 1.0


def _tool_available(name: str) -> bool:
    import shutil
    return shutil.which(name) is not None


def _load_reference_edges(cfg, keep=None):
    """Arestas de referencia STRING + BioGRID do cache (None se ausentes/erro).

    Best-effort: usadas so para desenhar arestas presa-presa conhecidas na rede;
    qualquer falta/erro retorna None sem quebrar o pipeline. `keep` restringe o STRING
    aos acessos de interesse (evita carregar a rede inteira).
    """
    try:
        import pandas as pd
        from bonder.db import string_biogrid
    except ImportError:
        return None
    sources = cfg.databases.get("sources", {})
    parts = []
    links = cfg.cache_path("string", "10090.links.txt.gz")
    aliases = cfg.cache_path("string", "10090.aliases.txt.gz")
    if Path(links).exists() and Path(aliases).exists():
        try:
            min_score = int((sources.get("string_mouse", {}) or {}).get("min_combined_score", 400))
            parts.append(string_biogrid.load_string_edges(links, aliases, min_score=min_score, keep=keep))
        except Exception:
            pass
    org_file = (sources.get("biogrid_mouse", {}) or {}).get("organism_file")
    if org_file:
        tab3 = cfg.cache_path("biogrid", org_file)
        if Path(tab3).exists():
            try:
                parts.append(string_biogrid.load_biogrid_edges(tab3))
            except Exception:
                pass
    if not parts:
        return None
    return pd.concat(parts, ignore_index=True) if len(parts) > 1 else parts[0]


def _file_record(path) -> Optional[Dict[str, Any]]:
    """Caminho, tamanho e sha256 de um arquivo de entrada (None se nao informado).

    Arquivo ausente ou diretorio nao tem hash: sha256 sai None, e quem reprova a
    entrada e a ingesta, com a mensagem dela.
    """
    if path is None:
        return None
    p = Path(path)
    if not p.is_file():
        return {"path": str(path), "bytes": None, "sha256": None}
    return {"path": str(path), "bytes": p.stat().st_size, "sha256": sha256_of(p)}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_pipeline(
    input_path,
    contrast: Dict[str, Any],
    run_id: str,
    cfg: Optional[BonderConfig] = None,
    report_tsv=None,
    enable_gpu_esm2: bool = False,
) -> Path:
    """Executa o pipeline para um contraste. Retorna o diretorio da corrida.

    O manifesto e gravado antes da primeira etapa e regravado a cada uma: corrida que
    cai no meio deixa registrado com que entrada rodou, ate onde foi e por que parou.
    """
    from bonder.gpu.detect import probe
    cfg = cfg or load_config()
    run_dir = cfg.run_path(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    steps: List[Dict[str, Any]] = []
    manifest: Dict[str, Any] = {
        "status": "running",
        "started_at": _utc_now(),
        "finished_at": None,
        "bonder_version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "input": str(input_path),
        "input_files": {"search_output": _file_record(input_path),
                        "report_tsv": _file_record(report_tsv)},
        "contrast": contrast,
        "parameters": {"dep": {"alpha": DEP_ALPHA, "lfc": DEP_LFC}},
        "tools": {
            "SAINTexpress-int": _tool_available("SAINTexpress-int"),
            "Rscript": _tool_available("Rscript"),
            "diann": _tool_available("diann"),
            "colabfold_batch": _tool_available("colabfold_batch"),
        },
        "device": probe().to_dict(),
        "provenance": None,
        "steps": steps,
    }

    def save_manifest():
        # troca atomica: quem le durante a corrida nunca ve um JSON pela metade
        tmp = run_dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=True), encoding="utf-8")
        tmp.replace(run_dir / "manifest.json")

    save_manifest()
    try:
        _run_steps(input_path, contrast, run_id, cfg, report_tsv, run_dir, manifest, save_manifest)
    except BaseException as e:  # inclui Ctrl+C: interrompida tambem nao pode ficar "running"
        manifest.update(status="failed", finished_at=_utc_now(),
                        error="%s: %s" % (type(e).__name__, e))
        save_manifest()
        raise
    manifest.update(status="completed", finished_at=_utc_now())
    save_manifest()
    return run_dir


def _run_steps(input_path, contrast, run_id, cfg, report_tsv, run_dir, manifest, save_manifest) -> None:
    """As etapas 1 a 9. Cada log_step regrava o manifesto."""
    steps = manifest["steps"]

    def log_step(name, status, **extra):
        steps.append({"step": name, "status": status, **extra})
        save_manifest()

    # 1) ingesta ------------------------------------------------------------
    baits_cfg = cfg.baits
    samples_cfg = cfg.samples.get("samples", [])
    ds = load_search_output(input_path, samples_cfg=samples_cfg, baits_cfg=baits_cfg,
                            report_tsv=report_tsv)
    manifest["provenance"] = ds.provenance
    ds.to_parquet(run_dir / "dataset")
    log_step("ingest", "ok", **ds.summary())

    # 2) QC -----------------------------------------------------------------
    qc_sum = qc.qc_summary(ds)
    (run_dir / "qc.json").write_text(json.dumps(qc_sum, indent=2, ensure_ascii=True), encoding="utf-8")
    log_step("qc", "ok", median_valid_values=qc_sum["median_valid_values"])

    # 3) limpeza ------------------------------------------------------------
    clean = ds.drop_contaminants_decoys()
    log_step("clean", "ok", n_proteins=int(clean.intensity.shape[0]))

    # referencia murina (opcional; usada p/ comprimento de prey e genes)
    mouse_ref = None
    fasta = cfg.cache_path("uniprot", "mouse.fasta")
    tsv = cfg.cache_path("uniprot", "mouse_idmap.tsv")
    if Path(fasta).exists() or Path(tsv).exists():
        mouse_ref = MouseReference.from_files(
            fasta if Path(fasta).exists() else None,
            tsv if Path(tsv).exists() else None,
        )

    # 4) especificidade: SAINT (+ MiST p/ isca viral) -----------------------
    saint_df = None
    saint_dir = run_dir / "saint"
    from bonder.scoring import saint as saint_mod, mist as mist_mod
    prey_lengths = mouse_ref.lengths if mouse_ref else None
    gene_map = mouse_ref.gene_map() if mouse_ref else None
    inputs = saint_mod.write_saint_inputs(clean, contrast, saint_dir,
                                          prey_lengths=prey_lengths, gene_map=gene_map)
    if _tool_available("SAINTexpress-int"):
        try:
            lst = saint_mod.run_saintexpress(inputs, saint_dir)
            saint_df = saint_mod.parse_saint_output(lst)
            log_step("saint", "ok", n_prey=int(saint_df.shape[0]))
        except Exception as e:
            log_step("saint", "erro", detail=str(e))
    else:
        log_step("saint", "pulado", detail="SAINTexpress-int ausente; inputs gerados em saint/")

    bait = cfg.bait(contrast["bait_id"]) if contrast.get("bait_id") in cfg.bait_ids() else {}
    if (bait.get("scoring") or {}).get("mist"):
        mist_inputs = mist_mod.write_mist_inputs(clean, contrast, run_dir / "mist")
        mist_out = None
        try:
            mist_out = mist_mod.run_mist(mist_inputs, run_dir / "mist")
        except Exception as e:
            log_step("mist", "erro", detail=str(e))
        log_step("mist", "ok" if mist_out else "pulado",
                 detail="MiST executado" if mist_out else "BONDER_MIST_CMD nao definido; inputs gerados")

    # 5) quantitativo: DEP/limma (R) ---------------------------------------
    dep_df = None
    from bonder.stats import prepare, runner
    dep_dir = run_dir / "dep"
    dep_inputs = prepare.write_dep_inputs(clean, contrast, dep_dir)
    if _tool_available("Rscript"):
        try:
            out_tsv = runner.run_dep(dep_inputs, dep_dir, alpha=DEP_ALPHA, lfc=DEP_LFC)
            dep_df = runner.parse_dep_results(out_tsv, contrast["test"], contrast["control"])
            log_step("dep", "ok", n_significant=int(dep_df.get("significant", []).sum()) if dep_df is not None else 0)
        except Exception as e:
            log_step("dep", "erro", detail=str(e))
    else:
        log_step("dep", "pulado", detail="Rscript ausente; inputs DEP gerados em dep/")

    # 6) background (CRAPome interno) --------------------------------------
    bg = crapome.internal_background(ds, [contrast["control"]])
    log_step("background", "ok")

    # 7) montagem ----------------------------------------------------------
    table = report.assemble_interactors(clean, contrast, saint_df=saint_df, dep_df=dep_df, background=bg)
    table_path = run_dir / "interactors.tsv"
    table.to_csv(table_path, sep="\t", index=False)
    log_step("assemble", "ok", n_candidates=int(table.shape[0]))

    # 8) anotacao + rede ---------------------------------------------------
    from bonder.annotate import build_interactome, to_cytoscape_json, export_graphml
    top = table.head(150)  # rede centrada nos melhores candidatos
    keep = set(top["prey"].astype(str)) if "prey" in top.columns else None
    ref_edges = _load_reference_edges(cfg, keep=keep)  # STRING + BioGRID (None se ausentes)
    g = build_interactome(contrast["bait_id"], top, edges=ref_edges)
    export_graphml(g, run_dir / "network.graphml")
    (run_dir / "network.json").write_text(
        json.dumps(to_cytoscape_json(g), indent=2, ensure_ascii=True), encoding="utf-8"
    )
    n_ref = 0 if ref_edges is None else int(ref_edges.shape[0])
    log_step("network", "ok", n_nodes=g.number_of_nodes(), n_edges=g.number_of_edges(),
             reference_edges=n_ref)

    # 9) figuras + results.json -------------------------------------------
    volcano = report.volcano_plot(dep_df, run_dir / "volcano.png", alpha=DEP_ALPHA, lfc=DEP_LFC)
    payload = {
        "run_id": run_id,
        "contrast": contrast,
        "summary": ds.summary(),
        "qc": qc_sum,
        "steps": steps,
        "top_interactors": table.head(50).to_dict(orient="records"),
        "artifacts": {
            "interactors_tsv": str(table_path.name),
            "network_graphml": "network.graphml",
            "network_json": "network.json",
            "volcano_png": volcano.name if volcano else None,
        },
    }
    report.write_results_json(run_dir, payload)
