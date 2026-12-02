# Ledger Reconciliation Engine

Motor determinístico de conciliação financeira em **Python 3.12**, com ingestão de extratos bancários (**CSV** e **OFX 1.x/2.x**) e lançamentos internos, matching em 4 camadas, classificação de divergências, trilha de auditoria append-only, idempotência na reimportação, **CLI (Typer)** e **API HTTP (FastAPI)**.

## Visão geral

Equipes financeiras precisam confrontar diariamente o extrato bancário com o razão interno (ledger) para identificar tarifas não lançadas, recebimentos pendentes, diferenças de taxa e liquidações em lote. Este motor implementa esse fluxo de ponta a ponta com:

- **Ingestão estrita**: leitura de extratos bancários em CSV e OFX (SGML 1.x e XML 2.x) e de lançamentos internos em CSV ou JSON.
- **Precisão monetária exata**: valores monetários validados com `Decimal` na borda e armazenados/calculados exclusivamente em **centavos inteiros (`int`)** — sem `float` em nenhum cálculo financeiro.
- **Idempotência em dois níveis**:
  - Por lote (`Idempotency-Key` com detecção de conflito `409` em payload divergente + `SHA-256` do conteúdo por conta/fonte).
  - Por transação (`fingerprint` determinístico via `external_id`/`FITID` quando presente, ou chave canônica por data/valor/descrição normalizada/índice de ocorrência), evitando duplicidade inclusive entre CSV e OFX sobrepostos que compartilhem `external_id`/`FITID`.
- **Pipeline de matching em 4 camadas**:
  1. `EXACT`: mesmo valor, mesma data e mesmo identificador (`external_id`/`reference`) ou descrição normalizada.
  2. `AMOUNT_DATE_TOLERANCE`: mesmo valor dentro da janela configurável de dias (`date_tolerance_days`), desempatado por proximidade de data e similaridade textual.
  3. `DESCRIPTION_SIMILARITY`: similaridade combinada (Jaccard de tokens + `SequenceMatcher`) dentro de tolerâncias de valor e data.
  4. `GROUPED_ONE_TO_MANY` e `GROUPED_MANY_TO_ONE`: soma exata de subconjuntos (ex.: 1 liquidação bancária de adquirente conciliada contra N vendas no ledger, ou N parcelas bancárias contra 1 fatura interna).
- **Relatórios e auditoria**: exportação em JSON e CSV (com neutralização contra *CSV formula injection*), fluxo de resolução manual de divergências (`OPEN` → `RESOLVED` | `IGNORED`) e trilha de auditoria persistida em SQLite via SQLAlchemy 2.0 com migrações versionadas.

## Arquitetura

```mermaid
flowchart LR
    subgraph Ingestao["1. Ingestão e Normalização"]
        CSV["Extrato / Ledger CSV"]
        OFX["Extrato OFX 1.x / 2.x"]
        JSON["API JSON"]
        NORM["Normalizador + Fingerprint SHA-256"]
    end

    subgraph Persistencia["2. Persistência SQLite + SQLAlchemy 2.0"]
        MIG["Migrações Versionadas (schema_migrations)"]
        DB[("import_batches\ntransactions\nreconciliation_runs\nmatch_groups\ndiscrepancies\naudit_events")]
    end

    subgraph Motor["3. Matching Determinístico (4 Camadas)"]
        L1["Camada 1: EXACT"]
        L2["Camada 2: AMOUNT_DATE_TOLERANCE"]
        L3["Camada 3: DESCRIPTION_SIMILARITY"]
        L4["Camada 4: GROUPED 1:N e N:1"]
        DISC["Classificador de Divergências"]
    end

    subgraph Interfaces["4. Interfaces"]
        CLI["CLI Typer (lre)"]
        API["API FastAPI (/api/v1/*)"]
        REP["Relatórios JSON / CSV"]
    end

    CSV --> NORM
    OFX --> NORM
    JSON --> NORM
    NORM --> DB
    MIG --> DB
    DB --> L1 --> L2 --> L3 --> L4 --> DISC --> DB
    CLI --> NORM
    CLI --> L1
    CLI --> REP
    API --> NORM
    API --> L1
    API --> REP
```

## Decisões de projeto

1. **Centavos inteiros (`int`) + `Decimal` na borda**: evita erros binários de ponto flutuante (`0.1 + 0.2 != 0.3`). Valores com mais de 2 casas decimais, `float`, `bool`, `NaN` ou `Infinity` são rejeitados explicitamente em vez de arredondados silenciosamente.
2. **Determinismo e independência de ordem**: todas as listas de transações são ordenadas por chave canônica antes de cada camada e todos os empates usam critérios determinísticos. Propriedades verificadas por testes *property-based* com **Hypothesis** (conservação monetária exata, ausência de *double-matching* e invariância sob permutação).
3. **Parser OFX puro Python**: suporta tanto OFX 1.x (SGML sem tags de fechamento, incluindo `CHARSET:1252`) quanto OFX 2.x (XML) sem dependências nativas frágeis.
4. **Controle de complexidade no agrupamento 1:N / N:1**: a busca de subconjuntos limita a janela de datas, o tamanho máximo do grupo (`max_group_size <= 6`), o número máximo de candidatos (`max_group_candidates <= 40`) e impõe um orçamento explícito de combinações avaliadas (`max_group_combinations`, padrão `50.000`, teto `100.000`), exigindo mesmo sinal e soma exata em centavos.
5. **Migrações SQL versionadas**: o esquema é aplicado de forma atômica e idempotente por `db/migrations.py` com controle na tabela `schema_migrations` e `PRAGMA foreign_keys=ON` / `journal_mode=WAL`.
6. **Segurança na borda HTTP e CSV**: respostas de erro no padrão RFC 7807 (`application/problem+json`), validação estrita Pydantic v2 (`extra="forbid"`), limite de 10 MiB por upload, bloqueio de *path traversal* e bytes `NUL`, e neutralização de fórmulas (`=`, `+`, `-`, `@`) na exportação CSV.

## Como rodar

### Pré-requisitos

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recomendado) ou `pip`

### Instalação local

```bash
uv sync --python 3.12
```

### Rodando o fluxo completo pela CLI com os dados sintéticos

```bash
uv run --python 3.12 lre init-db --db ./demo.db
uv run --python 3.12 lre import-bank examples/bank_statement.csv --account corp-brl-01 --db ./demo.db
uv run --python 3.12 lre import-bank examples/bank_statement.ofx --account corp-brl-01 --db ./demo.db
uv run --python 3.12 lre import-ledger examples/internal_ledger.csv --account corp-brl-01 --db ./demo.db
uv run --python 3.12 lre reconcile --account corp-brl-01 --amount-tolerance 50 --db ./demo.db
uv run --python 3.12 lre report 1 --format summary --db ./demo.db
```

### Subindo a API FastAPI

```bash
uv run --python 3.12 lre serve --host 127.0.0.1 --port 8000 --db ./demo.db
```

Documentação interativa disponível em `http://127.0.0.1:8000/docs`.

Principais endpoints:

| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/health` | Saúde do serviço e migrações aplicadas |
| `POST` | `/api/v1/imports/bank` | Upload de extrato bancário CSV ou OFX (`Idempotency-Key` opcional) |
| `POST` | `/api/v1/imports/ledger` | Upload de lançamentos internos CSV |
| `POST` | `/api/v1/imports/ledger/json` | Ingestão JSON de lançamentos internos |
| `GET` | `/api/v1/imports` | Lista lotes importados |
| `POST` | `/api/v1/reconciliations` | Executa conciliação para uma conta e período |
| `GET` | `/api/v1/reconciliations/{run_id}` | Detalhes, matches e divergências da execução |
| `GET` | `/api/v1/reconciliations/{run_id}/report?format=json\|csv` | Relatório JSON ou CSV |
| `PATCH` | `/api/v1/discrepancies/{discrepancy_id}` | Resolve ou ignora divergência com nota auditada |
| `GET` | `/api/v1/audit` | Consulta trilha de auditoria append-only |

### Docker

```bash
docker build -t ledger-reconciliation-engine .
docker run --rm -p 8000:8000 -v lre-data:/data ledger-reconciliation-engine
```

### Qualidade, tipagem estrita e testes

```bash
uv run --python 3.12 ruff check .
uv run --python 3.12 ruff format --check .
uv run --python 3.12 mypy src tests
uv run --python 3.12 pytest
```

## Exemplo de saída real

Executando os comandos da seção anterior sobre os dados sintéticos de `examples/`:

```text
{
  "batch_id": 1,
  "source": "BANK",
  "account_id": "corp-brl-01",
  "file_format": "CSV",
  "duplicate_batch": false,
  "total_rows": 7,
  "inserted_rows": 7,
  "skipped_duplicates": 0
}
{
  "batch_id": 2,
  "source": "BANK",
  "account_id": "corp-brl-01",
  "file_format": "OFX",
  "duplicate_batch": false,
  "total_rows": 5,
  "inserted_rows": 0,
  "skipped_duplicates": 5
}
```

> Note que as 5 transações presentes no arquivo `bank_statement.ofx` compartilham os mesmos `FITID` já importados via CSV e foram automaticamente ignoradas como duplicatas (`skipped_duplicates: 5`).

Saída do `lre report 1 --format summary`:

```text
Reconciliation Run #1 (corp-brl-01) - COMPLETED
  Bank transactions:   7 (total 4347.30)
  Ledger transactions: 7 (total 5670.00)
  Net difference:      -1322.70
  Match rate:          71.43%
  Matches by layer:    {'AMOUNT_DATE_TOLERANCE': 1, 'DESCRIPTION_SIMILARITY': 1, 'EXACT': 1, 'GROUPED_ONE_TO_MANY': 1}
  Discrepancies:       {'AMOUNT_MISMATCH': 1, 'DUPLICATE_SUSPECT': 1, 'MISSING_IN_BANK': 1, 'MISSING_IN_LEDGER': 2}
```

## Limitações conhecidas

- O banco padrão é **SQLite**, adequado para execução local, CLI e instâncias individuais; para alta concorrência multi-nó, recomenda-se adaptar a URL de conexão e constraints para PostgreSQL.
- O agrupamento 1:N / N:1 exige soma exata em centavos dentro do mesmo sinal e moeda, limitado por `max_group_size` (padrão 5, máximo 6), `max_group_candidates` (padrão 25, máximo 40) e orçamento `max_group_combinations` (padrão 50.000, máximo 100.000) para manter o tempo de execução previsível.
- A camada 2 (`AMOUNT_DATE_TOLERANCE`) concilia transações de mesmo valor dentro da janela de tolerância de dias mesmo quando as descrições diferem; caso a conta tenha múltiplos pagamentos distintos de mesmo valor no mesmo intervalo, recomenda-se reduzir `date_tolerance_days` ou priorizar identificadores (`external_id`/`reference`).
- A deduplicação automática entre arquivos de formatos diferentes (ex.: CSV e OFX sobrepostos) depende de ambos informarem o mesmo `external_id`/`FITID` (ou gerarem exatamente a mesma data, valor e descrição normalizada).
- A API não implementa autenticação própria nesta versão, assumindo execução em rede interna ou atrás de um gateway/proxy autenticador.

## Licença

Distribuído sob licença [MIT](LICENSE) — Copyright (c) 2026 EaRHickenbick.
