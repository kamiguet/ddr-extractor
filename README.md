# DDR Intelligence Platform

AI-powered system for extracting, analyzing, and verifying compliance in Daily Drilling Reports (DDRs), built for Sonatrach (Algeria's national oil and gas company). Developed as part of a Master's thesis in Smart Systems Engineering.

## Overview

Daily Drilling Reports are dense, semi-structured documents produced during drilling operations. Reviewing them manually for data extraction and regulatory/procedural compliance is slow and error-prone. This platform automates that process end-to-end: parsing raw reports, extracting structured drilling data, checking it against compliance rules, and letting engineers query the data conversationally.

## Key Features

- **Hybrid extraction pipeline** — combines rule-based regex parsing with LayoutLMv3 for layout-aware document understanding, handling multi-page surveys and inconsistent report formats
- **Local LLM inference** — runs Qwen2.5-7B locally via Ollama, avoiding external API calls for sensitive operational data
- **Compliance verification engine** — scores each report across three weighted dimensions:
  - Parametral compliance (40%) — drilling parameters within spec
  - Procedural compliance (35%) — correct sequence/procedure adherence
  - Temporal compliance (25%) — time-based rule checks (e.g. phase duration, hours-weighted logs)
- **RAG-based conversational access** — hybrid semantic + keyword retrieval over a MongoDB-backed knowledge base, with a dynamic learned-knowledge collection that grows as the system is used
- **Domain-specific parsing logic** — handles BHA tool type detection, depth parsing, mud type detection, pump liner targets, and flow rate limits

## Architecture

```
Raw DDR (PDF/text)
      │
      ▼
Extraction Layer (extractor.py)
  ├─ Regex-based structured field extraction
  └─ LayoutLMv3 for layout-aware parsing
      │
      ▼
MongoDB Atlas (ddr_sonatrach)
      │
      ▼
Compliance Engine ── scores against parametral / procedural / temporal rules
      │
      ▼
RAG Layer ── Qwen2.5-7B (local, via Ollama) + hybrid retrieval
      │
      ▼
Conversational Query Interface
```

## Tech Stack

- **Language:** Python
- **NLP/ML:** LayoutLMv3, Qwen2.5-7B (local inference via Ollama)
- **Database:** MongoDB Atlas
- **Retrieval:** Hybrid semantic + keyword search (RAG)

## Core Files

- `extractor.py` — main extraction pipeline
- `ddr_server_mongo.py` — server and MongoDB integration layer

## Status

Actively developed as part of an ongoing Master's thesis. Core extraction and compliance scoring are functional; RAG knowledge base continues to be refined with real report data.

## Notes

Some data and configuration details are omitted or sanitized for confidentiality, since this system was built for operational use with Sonatrach.
