# CloudFS + SharePoint — Guia Rápido

## 1. Compilar e carregar a extensão

```bash
git submodule update --init --recursive
make release
```

A extensão não é assinada, então o DuckDB precisa ser iniciado com `-unsigned`:

```bash
duckdb -unsigned
```

```sql
LOAD 'build/release/extension/cloudfs/cloudfs.duckdb_extension';
SELECT cloudfs_version();
```

Uma extensão carregável só funciona com a versão exata do DuckDB contra a qual
foi compilada (atualmente v1.5.4).

______________________________________________________________________

## 2. Criar o secret do SharePoint

As credenciais chegam ao CloudFS **apenas** pelo gerenciador de secrets do
DuckDB. Não há leitura de variáveis de ambiente.

Três providers estão registrados para `TYPE sharepoint`:

| `PROVIDER`           | Parâmetros                                               | Quando usar                    |
| -------------------- | -------------------------------------------------------- | ------------------------------ |
| `oauth` (padrão)     | `TENANT_ID`, `CLIENT_ID`, `OAUTH_SCOPE`, `PERSIST_TOKEN` | Login interativo (device code) |
| `client_credentials` | `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET`, `OAUTH_SCOPE` | Servidor, sem interação        |
| `token`              | `TOKEN`                                                  | Access token já obtido         |

`OAUTH_SCOPE` é o escopo OAuth pedido à Microsoft. `SCOPE` é outra coisa: a
opção do DuckDB que limita o secret a um prefixo de caminho (`spfs://...`).

```sql
-- Interativo: abre o fluxo de device code no primeiro acesso.
-- PERSISTENT + PERSIST_TOKEN (padrão true) guarda o refresh token,
-- para que o próximo processo não precise autenticar de novo.
CREATE PERSISTENT SECRET sharepoint_oauth (
    TYPE sharepoint,
    PROVIDER oauth,
    TENANT_ID 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'
);
```

```sql
-- Headless (app-only).
-- Atenção: o comando fica no histórico da CLI em texto claro.
CREATE SECRET sharepoint_app (
    TYPE sharepoint,
    PROVIDER client_credentials,
    TENANT_ID 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx',
    CLIENT_ID 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx',
    CLIENT_SECRET 'seu-client-secret'
);
```

De onde tirar cada credencial: [CREDENTIALS.md](CREDENTIALS.md).

______________________________________________________________________

## 3. Formato das URLs `spfs://`

```
spfs://<host>/<sites|teams|personal>/<Nome>/<caminho>
```

O **host é obrigatório**. O primeiro segmento depois dele precisa ser `sites`,
`teams` ou `personal` — é assim que o parser separa o site do caminho dentro
dele (`src/providers/sharepoint/sharepoint_backend.cpp:11-45`).

| URL                                                           | Válida             |
| ------------------------------------------------------------- | ------------------ |
| `spfs://contoso.sharepoint.com/sites/Vendas/Documentos/a.csv` | sim                |
| `spfs://contoso.sharepoint.com/teams/Eng/Docs/a.parquet`      | sim                |
| `spfs://sites/Vendas/Documentos/a.csv`                        | não — sem host     |
| `spfs://contoso.sharepoint.com/Vendas/a.csv`                  | não — sem `sites/` |

______________________________________________________________________

## 4. Consultar

```sql
-- Listar
SELECT * FROM ls('spfs://contoso.sharepoint.com/sites/Vendas/Documentos/');

-- Ler Parquet direto; só o footer e as colunas projetadas são baixados
SELECT * FROM 'spfs://contoso.sharepoint.com/sites/Vendas/Dados/vendas.parquet';

-- CSV e JSON
SELECT * FROM read_csv('spfs://contoso.sharepoint.com/sites/Vendas/Dados/relatorio.csv');
SELECT * FROM read_json('spfs://contoso.sharepoint.com/sites/Vendas/Dados/dados.json');

-- Metadados e uso de espaço
SELECT name, size FROM stat('spfs://contoso.sharepoint.com/sites/Vendas/Dados/relatorio.csv');
SELECT * FROM du('spfs://contoso.sharepoint.com/sites/Vendas/Dados/');

-- Vários arquivos
CREATE TABLE consolidado AS
SELECT * FROM read_csv('spfs://contoso.sharepoint.com/sites/Marketing/Dados/*.csv');
```

Escrita é sequencial: o arquivo sobe conforme é escrito e só fica visível ao ser
fechado.

```sql
COPY (SELECT * FROM minha_tabela)
TO 'spfs://contoso.sharepoint.com/sites/Vendas/Documentos/saida.parquet'
(FORMAT PARQUET);
```

Copiar do SharePoint para o OneDrive — note que em `odfs://` o **primeiro
segmento é o dono do drive** (`me` ou o UPN do usuário), não uma pasta:

```sql
COPY (
    SELECT * FROM 'spfs://contoso.sharepoint.com/sites/Financeiro/Relatorios/vendas.parquet'
) TO 'odfs://me/Backups/vendas.parquet' (FORMAT PARQUET);
```

______________________________________________________________________

## 5. Problemas comuns

**`cloudfs: no secret matches '<url>'`** — nenhum secret cobre essa URL. Crie um
com `CREATE SECRET` (seção 2). Se o secret existe mas não casa, confira o
`SCOPE`.

**`No files found`** — quase sempre a URL está sem host ou sem o segmento
`sites/`. Compare com a tabela da seção 3.

**Extensão não carrega** — a versão do DuckDB precisa bater exatamente com a
usada no build. Confira com `SELECT version();` e recompile se necessário.

______________________________________________________________________

## Referência rápida

| Função           | Uso                  |
| ---------------- | -------------------- |
| `ls()`           | Listar arquivos      |
| `stat()`         | Metadados de arquivo |
| `du()`           | Uso de espaço        |
| `read_csv()`     | Ler CSV              |
| `read_json()`    | Ler JSON             |
| `read_parquet()` | Ler Parquet          |
| `COPY ... TO`    | Escrever             |

Próximos passos: [CREDENTIALS.md](CREDENTIALS.md) para as credenciais,
[DEVELOPMENT.md](DEVELOPMENT.md) para o fluxo de desenvolvimento.
