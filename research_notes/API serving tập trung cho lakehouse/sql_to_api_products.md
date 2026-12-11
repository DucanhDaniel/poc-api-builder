# SQL-to-API / Data API products vs. "centralized API serving + management for a self-hosted lakehouse" (StarRocks + HDFS/Iceberg, on-prem Vietnam)

Research date: 2026-12-09. Evaluation criteria used throughout:
(a) API generation from SQL, (b) consumer/app/key management + OAuth2, (c) per-consumer quotas (requests AND rows/bytes), (d) governance (catalog, RLS/CLS, audit), (e) large-result / async export, (f) on-prem self-hosting, (g) lakehouse engine support (StarRocks, Trino, Iceberg on HDFS).

Note on method: ~25 tool calls. Some vendor docs could not be fetched (Fusio docs site refused connection; forum.starrocks.io DNS failure; PostgREST docs 429; some Starburst pages 404). Items not verified in this session are explicitly flagged and moved to Gaps.

---

## Q1. What does each product actually provide against criteria (a)-(g)?

### Takeaway
No product found covers all seven criteria. Products split into three families: (1) SaaS "pipe-to-endpoint" platforms (Tinybird, Propel, Fabric GraphQL) that have good endpoint/token ergonomics but are SaaS/cloud-bound and tied to their own engine; (2) engine-native SQL-over-HTTP APIs (StarRocks HTTP SQL API, Arrow Flight SQL in StarRocks/Doris/Dremio, Databricks/Snowflake statement APIs, Trino client protocol) that execute arbitrary SQL with engine-user credentials but have no consumer/app/quota management; (3) self-hostable generators / gateways (DAB, Hasura, Cube Core, PostgREST, Fusio, WSO2 MI data services) that generate APIs but each lack either lakehouse engine support, data-volume quotas, or governance integration.

### Cited Findings

**Tinybird (ClickHouse-based SaaS)**
- (a) Pipes (SQL) are published as REST endpoints invoked by name, e.g. `/v0/pipes/top_pages.json`; output formats `.json`, `.csv`, `.ndjson`, `.parquet`, `.prometheus` — [Tinybird Endpoints docs](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)
- (b) Static tokens (need READ on the endpoint) for backends; JWTs for browser/multi-tenant use, which "can provide scoped access, fixed parameters, filters, expiration, and rate limits" — [Tinybird Endpoints docs](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)
- (c) Exceeding limits returns HTTP 429 with `X-RateLimit-Limit/Remaining/Reset` headers; query stats header `X-DB-Statistics` exposes `result_rows`/`result_bytes` (stats, not a documented per-consumer byte quota) — [Tinybird Endpoints docs](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)
- (e) Default endpoint request timeout 10 s (HTTP 408); GET URI limit ~2 KB (HTTP 414) — [Tinybird Endpoints docs](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)
- (f) "Self-managed regions" launched in beta March 2025: data plane (Tinybird Local container on Kubernetes) in customer cloud while **Tinybird Cloud manages the control plane**; AWS only (GCP/Azure "coming soon"); docs say beta, "development environments only, avoid production workloads"; launch post noted single-node, no HA; upgrades are manual redeploys — [Tinybird self-managed docs](https://www.tinybird.co/docs/forward/core-concepts/self-managed); [Tinybird blog: tb infra (2025-03-21)](https://www.tinybird.co/blog/2025-03-21-tb-infra); [Self-managed regions (v2 docs)](https://tinybird.co/docs/v2/get-started/install-tinybird/self-managed). Conflict: launch blog framed it as production-usable; current docs say avoid production.
- (g) Engine is Tinybird's own ClickHouse; data must be ingested into Tinybird — no StarRocks/Trino/Iceberg-on-HDFS query federation documented in the sources read — [Tinybird Endpoints docs](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)

**Propel Data (serverless ClickHouse + GraphQL/SQL API SaaS)**
- 2024 material describes Propel offering a Rockset-migration service to its "Serverless ClickHouse" platform — [plushcap copy of Propel blog](https://plushcap.com/content/propel-data/blog/rockset-migration-service)
- On 2026-12-09, `https://www.propeldata.com/` returned a 307 redirect to a GoDaddy "domain for sale" parking page (observed directly via fetch) — [propeldata.com](https://www.propeldata.com/). Fivetran still lists a Propel destination page — [Fivetran docs](https://fivetran.com/docs/destinations/propel). No shutdown announcement found.
- SaaS-only in all sources found; no self-host.

**Cube (Cube Core OSS vs Cube Cloud)**
- (a) Semantic-layer-generated APIs: SQL (Postgres-compatible with `MEASURE`), REST (JSON), GraphQL, Meta API; also Chat API and MCP server — [Cube docs: introduction](https://docs.cube.dev/docs/introduction)
- "The same Cube Core that powers Cube is what we maintain as open-source; data models port unchanged between the two." Workbooks, dashboards, Analytics Chat, embedded analytics are platform (Cloud) surfaces — [Cube docs: introduction](https://docs.cube.dev/docs/introduction)
- (d) Access policies in Python/JS enforced at the semantic layer, from row-level rules to tenant-aware models — [Cube docs: introduction](https://docs.cube.dev/docs/introduction)
- Caching: pre-aggregations stored in Cube Store (distributed caching engine) with aggregate-awareness routing — [Cube docs: introduction](https://docs.cube.dev/docs/introduction)
- (g) Built-in data sources include Trino, Presto, Athena, Hive/SparkSQL, ClickHouse, Databricks, MySQL, DuckDB, etc. **StarRocks and Doris are not listed** (built-in or community); Dremio only as third-party driver — [Cube data sources](https://docs.cube.dev/admin/connect-to-data/data-sources). A StarRocks community forum thread "Getting cube.dev quickstart to work with StarRocks" exists (content could not be fetched) — [StarRocks forum](https://forum.starrocks.io/t/getting-cube-dev-quickstart-to-work-with-starrocks/156)

**Hasura (v2 and DDN/v3)**
- Hasura v2 is now labelled "legacy Hasura products"; pricing page points to DDN as "next-gen ... now generally available" — [Hasura v2 pricing](https://hasura.io/pricing/v2)
- v2 Cloud Professional includes role-based API depth/node/rate limits, operation allow lists, multiple JWT secrets, observability; Enterprise adds SAML SSO, dedicated infra, unlimited caching/read replicas; Snowflake, SQL Server, BigQuery, Athena listed as data connectors — [Hasura v2 pricing](https://hasura.io/pricing/v2)
- DDN: the engine and all data connectors are open source and can run on own infrastructure — [Hasura FAQ](https://hasura.io/docs/3.0/faq); but **fully self-hosted control plane + data plane is a premium offering requiring an enterprise license** (contact sales) — [Hasura Private DDN self-hosted](https://hasura.io/docs/3.0/private-ddn/architecture/self-hosted)
- License-agreement definitions of "Self-Hosted Edition" changed between July 2024 (Hasura-hosted control plane, customer data plane) and April 2025 versions — [MSSLA 07/24](https://hasura.io/legal/mssla/0724); [MSSLA current](https://hasura.io/legal/mssla)
- (g) DDN Trino connector, Apache-2.0, released 2025-01-24 — [Hasura Trino connector](https://hasura.io/connectors/trino); [Build with Trino](https://hasura.io/docs/3.0/how-to-build-with-ddn/with-trino). No StarRocks connector found.

**Microsoft Fabric API for GraphQL**
- Sources: Fabric Data Warehouse, Fabric SQL database, Lakehouse via SQL Analytics Endpoint (locale pages differ on extra sources such as Azure SQL, mirrored DBs) — [Fabric API for GraphQL overview](https://learn.microsoft.com/en-us/fabric/data-engineering/api-graphql-overview)
- SQL Analytics Endpoint sources (Lakehouses, mirrored DBs) are read-only — [Fabric GraphQL limits (updated 2026-08-04)](https://learn.microsoft.com/en-us/fabric/data-engineering/api-graphql-limits)
- Limits: default page 100 items; max pagination 100,000 items total; max response 64 MB; request timeout 100 s; max depth 10; max 1000 attached objects; stored-procedure entities have no pagination/filter/order — [Fabric GraphQL limits](https://learn.microsoft.com/en-us/fabric/data-engineering/api-graphql-limits)
- FAQ (some locales): service principals "not supported currently"; caller must be workspace member with contributor role; described as preview — [Fabric GraphQL FAQ](https://learn.microsoft.com/en-ca/fabric/data-engineering/graphql-faq) (possibly dated; not reconciled against current English FAQ)
- (f) Fabric is a Microsoft SaaS; no on-prem option (inferred from product nature; not stated on pages read).

**Microsoft Data API Builder (DAB)**
- (a) Open-source, config-based (single JSON file) engine generating REST + GraphQL (and MCP since v1.7) over tables, views, stored procedures; pagination, filtering, sorting, column selection, relationships, aggregation for SQL family — [DAB overview (updated 2026-05-05)](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- (g) Supported DBs: SQL Server/Azure SQL, Azure Cosmos DB, PostgreSQL, MySQL (+ multiple data sources at once) — **no StarRocks/Trino/Iceberg** — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- (b)(d) Auth: Unauthenticated (behind trusted front end, default), Entra ID, custom JWT (Okta, Auth0, Keycloak), App Service EasyAuth, Simulator; policy engine with per-role permissions; claims passed to SQL session context — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- (f) MIT license, "truly free, with no premium tier", runs on-prem or any cloud; OpenTelemetry, health checks, OpenAPI, in-memory REST caching — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- No consumer/app registry, key issuance, or quotas are described on the overview — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)

**StarRocks native HTTP SQL API (v3.2+) and Arrow Flight SQL (v3.5.1+)**
- `POST /api/v1/catalogs/<catalog>/databases/<db>/sql` and `POST /api/v1/catalogs/<catalog>/sql`; v3.2.0 internal tables only, external catalogs (e.g., Iceberg/Hive) from v3.2.1 — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- Only SELECT, SHOW, EXPLAIN, KILL; one statement per request; body `{query, sessionVariables}`; HTTP Basic auth with StarRocks user/password (examples even show empty root password); NDJSON streamed via chunked transfer with `meta`, `data`, `statistics` (scanRows, scanBytes, returnRows) objects — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- If an error occurs after streaming began, response is still HTTP 200 with partial results and the connection is closed — clients must detect truncation — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- No pagination, row/size limits, rate limiting, or TLS discussion on the page; all examples use `http://` — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- Arrow Flight SQL from v3.5.1: separate `arrow_flight_port` on FE and BE (example 9408/9419), ADBC and JDBC drivers, optional Arrow Flight proxy (`arrow_flight_proxy_enabled`, default true) for clients that cannot reach BEs — [StarRocks Arrow Flight](https://docs.starrocks.io/docs/unloading/arrow_flight/)

**Apache Doris**
- Arrow Flight SQL since Doris 2.1, labelled "experimental ... not recommended for production use"; enable via `arrow_flight_sql_port` in fe.conf/be.conf; client pulls results directly from BE endpoint; claims "tens to hundreds of times" faster than MySQL/JDBC in some scenarios — [Doris Arrow Flight SQL (4.x)](https://doris.apache.org/docs/4.x/connection-integration/arrow-flight-sql/)
- Limitations: clients must reach BEs (or use `public_host`/proxy port/reverse proxy); shares connection limits with MySQL (`qe_max_connection` 1024, `max_user_connections` 100); unclosed connections cause `invalid bearer token`; token cache LRU can evict live connections; auth tokens expire after 3 days by default; parallel multi-BE reads limited — [Doris Arrow Flight SQL (4.x)](https://doris.apache.org/docs/4.x/connection-integration/arrow-flight-sql/)
- Mailing-list note: results aggregated to one BE by default; behind Nginx clients may be routed to a BE not holding results — [Doris commits ML](https://mid.mail-archive.com/commits@doris.apache.org/msg457021.html)

**Databricks SQL Statement Execution API (SaaS, cloud-only)**
- INLINE disposition (JSON_ARRAY) fails and cancels the statement if result >25 MiB; EXTERNAL_LINKS for larger results (JSON_ARRAY, CSV, ARROW_STREAM) via presigned URLs per chunk; `wait_timeout` 5-50 s (default 10 s), `0s` for async, poll `GET /api/2.0/sql/statements/{id}`; `row_limit`/`byte_limit` with `truncated` flag; after last chunk fetched the statement is closed — [Databricks SQL statement execution tutorial](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial)
- Auth: PAT, OAuth tokens (recommended), service-principal tokens; Unity Catalog/table ACLs govern data; "Only the user who runs a statement can fetch its results"; presigned URLs grant read to anyone holding them until expiry — [Databricks tutorial](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial)

**Snowflake SQL API (SaaS)**
- `/api/v2/statements`: submit, check status, cancel, fetch results concurrently in partitions (partition count/size decided by Snowflake); PUT/GET unsupported; session/transaction commands only within multi-statement requests; Arrow-returning Python/Java procedures fail; fetching some results consumes cloud-services credits — [Snowflake SQL API intro](https://docs.snowflake.com/en/developer-guide/sql-api/intro)

**Dremio**
- REST job-results endpoint: max `limit` 500 rows per call (default 100), paginate with offset; Dremio support says use ODBC/JDBC/Arrow Flight for full result sets — [Dremio job results API](https://docs.dremio.com/software/api/job/job-results); [Dremio KB: REST returns only 100 rows](https://support.dremio.com/hc/en-us/articles/15069629428379-Why-does-my-Rest-API-SQL-query-return-only-100-rows)
- Community reports of offset pagination returning fewer rows than expected (older versions) — [Dremio community](https://community.dremio.com/t/rest-api-sql-bug-with-offset/4870); [Dremio community 499 rows](https://community.dremio.com/t/rest-api-job-results-500-row-limit-actually-499/1430)

**Trino / Starburst**
- Trino client protocol is a sequence of REST calls to the coordinator (drivers wrap it) — [Trino client protocol](https://trino.io/docs/current/client/client-protocol.html)
- Spooling protocol: workers write result segments to object storage, client downloads, data removed after download; chunk size 2-128 MB pre-compression; Galaxy enables by default, Starburst Enterprise admins must configure — [Starburst blog: spooling](https://www.starburst.io/blog/trino-spooling-protocol/); [Starburst: retrieval modes](https://www.starburst.io/blog/comparing-trino-spooling-protocol-client-retrieval-modes/)
- Starburst Enterprise "data products" = curated datasets + metadata, organized into domains — [Starburst data products](https://docs.starburst.io/latest/data-products.html); a separate Starburst Enterprise REST API covers built-in access control and data products management (`/api/v1/dataProduct/products/`, basic auth, OpenAPI at `api/v1/openApi`) — [Starburst Enterprise REST API (443-e)](https://dell.starburst.io/443-e/starburst-rest-api.html). This is a management API, not a consumer-facing data endpoint.
- Starburst Enterprise deploys on Kubernetes, Starburst Admin, local install (self-hostable, commercial) — [Starburst data products page nav](https://docs.starburst.io/latest/data-products.html)

**Fusio (open-source API management, PHP)**
- Apache-2.0; exposes SQL/NoSQL databases as REST APIs; PHP/JS actions; developer portal with docs/testing/keys; "Subscription plans, quotas, and automated billing"; SDK generation (C#, Go, Java, JS, PHP, Python); OpenAPI for Backend/Consumer/System APIs; Docker deploy with MySQL 8; internal DB MySQL/PostgreSQL/SQLite — [Fusio GitHub](https://github.com/apioo/fusio)
- Fusio's own docs site (docs.fusio-project.org) refused connections during this session, so rate-limit/OAuth2 details were not re-verified externally.

**WSO2 Micro Integrator data services**
- Queries exposed as REST resources (resource path + query ID), JSON/XML out of the box, auto-generated Swagger; streaming on by default (data sent as generated, low server memory); OData v4 support — [WSO2 MI 4.2.0 data services](https://mi.docs.wso2.com/en/4.2.0/reference/synapse-properties/data-services/); [WSO2 KB: data services streaming](https://wso2.com/library/knowledge-base/large-scale-data-transfer-data-services-streaming/); [Swagger for data services](https://ei.docs.wso2.com/en/latest/micro-integrator/use-cases/examples/data_integration/swagger-data-services/)
- No built-in limit/offset pagination found; community posts implement skip/take manually — [Yenlo blog](https://www.yenlo.com/blogs/implementing-api-pagination-with-afas-in-wso2-micro-integrator/)

### Inferences
- Capability matrix (Y = yes, P = partial, N = no, ? = unverified):

| Product | (a) SQL→API | (b) consumer/app/OAuth2 | (c) req quota / data quota | (d) governance | (e) large/async | (f) on-prem | (g) StarRocks / Trino / Iceberg-HDFS |
|---|---|---|---|---|---|---|---|
| Tinybird | Y | Y (tokens, JWT) | Y / N (stats only) | P (JWT fixed params) | N (10 s timeout) | P (beta, AWS, cloud control plane) | N / N / N |
| Propel | Y (was) | Y (was) | ? | ? | ? | N | N — likely defunct |
| Cube Core | Y (semantic) | P (JWT/security ctx; no app registry) | N / N | P (access policies) | P (pre-aggs; no export) | Y | N (no driver) / Y / via Trino |
| Hasura DDN | Y (GraphQL) | P | P (v2 Pro/EE rate limits) / N | P (permissions) | N | P (full self-host = enterprise license) | N / Y / via Trino |
| Fabric GraphQL | Y | P (Entra; SP limits) | N / N | P (Fabric) | N (64 MB, 100k items) | N | N |
| DAB | Y (tables/views/SPs) | P (JWT, roles; no app registry) | N / N | P (policy engine) | N | Y (MIT) | N / N / N |
| StarRocks HTTP SQL | raw SQL | N (Basic, DB user) | N / N | P (StarRocks RBAC) | P (streaming NDJSON) | Y | Y native |
| StarRocks/Doris Arrow Flight | raw SQL | N | N / N | P (engine RBAC) | Y (bulk columnar) | Y | Y native |
| Databricks / Snowflake SQL API | raw SQL | P (OAuth/PAT) | N / P (row/byte_limit per call) | Y (UC / Snowflake) | Y (async, presigned chunks) | N | N |
| Dremio REST | raw SQL | P | N / N | P | N via REST (500 rows), Y via Flight | Y (Dremio Software) | P (Iceberg yes) |
| Trino/Starburst | raw SQL | N/P | N / N | Y in Starburst (commercial) | Y (spooling) | Y | P/Y/Y (StarRocks only via connector) |
| Fusio | Y (SQL actions) | Y (apps, portal, plans) | Y / N (no row/byte quota found) | N (no catalog/RLS) | N | Y (Apache-2.0) | Only via generic SQL connection; not verified |
| WSO2 MI DSS | Y (queries) | P (needs WSO2 APIM for keys) | N (in MI alone) | N | P (streaming) | Y | via JDBC (MySQL protocol for StarRocks) — not verified |

- The engine-native APIs (StarRocks HTTP SQL, Arrow Flight) are the only components with first-class StarRocks + Iceberg external catalog reach, but they authenticate with database users, not API consumers.

### Gaps
- PostgREST, Supabase, Directus, NocoDB: no sources fetched this session (PostgREST docs returned 429). From prior knowledge (unverified here): all are PostgreSQL-centric (Directus/NocoDB also MySQL etc.), none target StarRocks/Trino; PostgREST relies on Postgres roles + RLS and JWT with a `db-max-rows` cap and has no built-in rate limiting. Report writer should treat as unverified.
- Tinybird JWT `fixed_params` / per-JWT rate-limit syntax and the Limits page were not read.
- Cube Core license (believed Apache-2.0) and exact Core-vs-Cloud feature split not confirmed from docs page read.
- Hasura v2 Community Edition license and v2 EOL date not confirmed.
- Doris HTTP SQL query endpoint: not documented on the Arrow Flight page; not researched further.

---

## Q2. Where exactly does each fall short for an on-prem StarRocks + HDFS/Iceberg lakehouse?

### Takeaway
The recurring shortfalls are: SaaS/cloud lock-in (Tinybird, Propel, Fabric, Databricks, Snowflake), missing StarRocks support (Cube, DAB, Hasura), missing consumer/quota layer (all engine-native APIs), and missing data-volume quotas + governance integration (Fusio, WSO2 MI, DAB).

### Cited Findings
- Tinybird self-managed still has Tinybird Cloud as control plane and is beta/dev-only, AWS-only → fails on-prem Vietnam requirement — [Tinybird self-managed docs](https://www.tinybird.co/docs/forward/core-concepts/self-managed)
- Propel domain parked for sale → not a viable vendor — [propeldata.com redirect](https://www.propeldata.com/)
- Cube: no StarRocks/Doris driver in the data sources list — [Cube data sources](https://docs.cube.dev/admin/connect-to-data/data-sources)
- DAB: only SQL Server/Azure SQL, Cosmos DB, PostgreSQL, MySQL — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- Hasura DDN: full self-host requires enterprise license — [Hasura self-hosted](https://hasura.io/docs/3.0/private-ddn/architecture/self-hosted); only Trino connector for lakehouse — [Hasura Trino connector](https://hasura.io/connectors/trino)
- Fabric GraphQL: SaaS, read-only on lakehouse, 64 MB / 100k items / 100 s caps — [Fabric GraphQL limits](https://learn.microsoft.com/en-us/fabric/data-engineering/api-graphql-limits)
- StarRocks HTTP SQL API: Basic auth with DB credentials, SELECT/SHOW/EXPLAIN/KILL only, no pagination/limits/rate limiting documented, partial results returned as HTTP 200 on mid-stream error — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- Doris Arrow Flight: experimental/not for production, BE reachability, connection caps — [Doris Arrow Flight SQL](https://doris.apache.org/docs/4.x/connection-integration/arrow-flight-sql/)
- Databricks INLINE 25 MiB cap; presigned URL bearer semantics — [Databricks tutorial](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial)
- Dremio REST 500-row cap per page — [Dremio job results](https://docs.dremio.com/software/api/job/job-results)
- Starburst data products: curated datasets with a management REST API; no per-consumer API key/quota described in pages read — [Starburst data products](https://docs.starburst.io/latest/data-products.html); [Starburst REST API](https://dell.starburst.io/443-e/starburst-rest-api.html)
- Fusio: plans/quotas/portal present but generic DB connections; README lists no lakehouse engine, catalog, or RLS integration — [Fusio GitHub](https://github.com/apioo/fusio)
- WSO2 MI: no built-in pagination — [Yenlo](https://www.yenlo.com/blogs/implementing-api-pagination-with-afas-in-wso2-micro-integrator/); streaming yes — [WSO2 KB](https://wso2.com/library/knowledge-base/large-scale-data-transfer-data-services-streaming/)

### Inferences
- For StarRocks specifically, MySQL-protocol compatibility means generators with a MySQL driver (DAB, Cube MySQL driver, Fusio, WSO2 MI via JDBC) may partially work, but none of them list StarRocks as supported; DAB's MySQL support relies on MySQL-specific metadata queries which may break on StarRocks (unverified — the user's own PoC in this repo is the better evidence).
- No product found offers **data-volume quotas** (rows/bytes per consumer per period). Tinybird and StarRocks expose per-query `result_rows/result_bytes`/`scanBytes` statistics that could feed such a quota, but none enforce it per consumer.

### Gaps
- Whether DAB/Cube/Hasura actually run against StarRocks via MySQL driver: no authoritative source found.
- Fusio rate-limit semantics (per app/user/plan, timespan) not re-verified (docs site unreachable).

---

## Q3. Which come closest to "complete", and what is missing?

### Takeaway
Closest per family: Tinybird (best endpoint + token + rate-limit UX, but SaaS & own engine); Starburst Enterprise (governance + spooling + data products + self-host, but no API-consumer/quota layer and commercial); Fusio (+ engine) for management (apps, plans, quotas, portal, Apache-2.0, self-host) but no lakehouse governance/large-export. The premise "no one has fully built centralized API serving + management for self-hosted lakehouse data" is supported by the evidence gathered — no product combines (b)+(c data-volume)+(d)+(e)+(f)+(g StarRocks).

### Cited Findings
- Tinybird combines SQL→endpoint, tokens/JWT with filters/fixed params/rate limits, 429 headers, multi-format output — [Tinybird endpoints](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints) — but self-managed is beta, dev-only, cloud control plane — [Tinybird self-managed](https://www.tinybird.co/docs/forward/core-concepts/self-managed)
- Starburst: spooling protocol for large results — [Starburst spooling](https://www.starburst.io/blog/trino-spooling-protocol/); data products + access-control REST API — [Starburst REST API](https://dell.starburst.io/443-e/starburst-rest-api.html)
- Fusio: developer portal, keys, subscription plans, quotas, billing, OpenAPI, SDKs, Apache-2.0, Docker — [Fusio GitHub](https://github.com/apioo/fusio)
- Databricks Statement API shows the reference pattern for async + large export (wait_timeout, polling, EXTERNAL_LINKS chunks, Arrow/CSV) — [Databricks tutorial](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial) — but SaaS-only.
- Cube Core: semantic APIs + access policies + pre-aggregation caching, self-hostable — [Cube intro](https://docs.cube.dev/docs/introduction) — but no StarRocks driver — [Cube data sources](https://docs.cube.dev/admin/connect-to-data/data-sources)

### Inferences
- What is missing in every option for this user: (1) per-consumer data-volume quotas (rows/bytes); (2) a consumer identity that maps to engine-level RLS/CLS (StarRocks RBAC / Ranger) rather than one shared service account; (3) integrated async export (Databricks-style job + presigned chunks) on-prem over StarRocks/Iceberg; (4) catalog integration (OpenMetadata etc.) linking API endpoints to datasets and lineage; (5) unified audit across gateway + engine.
- A realistic "closest" self-hosted composition: StarRocks (HTTP SQL / Arrow Flight) as execution + an API manager (Fusio/WSO2 APIM/own FastAPI layer) for consumers/quotas + custom async-export service. This matches the repo's existing direction (Fusio, DAB, WSO2 MI, own FastAPI "Data API Platform").

### Gaps
- No independent benchmark or analyst report comparing these products on this exact requirement was found.

---

## Q4. Known security weaknesses / documented limitations

### Takeaway
Documented risks cluster around credential handling (engine Basic auth, presigned URLs, long-lived tokens), truncated/partial results, and hard caps on response size/pagination.

### Cited Findings
- StarRocks HTTP SQL API: Basic auth per request, examples over plain `http://` and with empty root password; mid-stream errors return HTTP 200 with partial data — [StarRocks HTTP SQL API](https://docs.starrocks.io/docs/sql-reference/http_sql_api/)
- Doris Arrow Flight: server-side auth token cache, tokens expire after 3 days by default, LRU eviction can kill live connections; shares MySQL connection limits (1024 / 100 per user) — [Doris Arrow Flight SQL](https://doris.apache.org/docs/4.x/connection-integration/arrow-flight-sql/)
- Databricks EXTERNAL_LINKS: "Each URL grants its holder read access to the corresponding result file until the URL expires"; do not send auth header to presigned URLs — [Databricks tutorial](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial)
- Tinybird tokens can be passed as `token` query parameter (risk of leaking into logs/referrers) as well as Bearer header — [Tinybird endpoints](https://www.tinybird.co/docs/forward/work-with-data/publish-data/endpoints)
- Fabric GraphQL: 64 MB response cap, 100,000-item pagination ceiling, 100 s timeout; SP-backed entities lack pagination — [Fabric GraphQL limits](https://learn.microsoft.com/en-us/fabric/data-engineering/api-graphql-limits)
- Dremio REST: 500-row pages; reported inconsistent offset pagination — [Dremio job results](https://docs.dremio.com/software/api/job/job-results); [Dremio community](https://community.dremio.com/t/dremio-rest-api-not-retrieving-500-records-with-offset-and-limit/2948)
- Snowflake SQL API: result fetch can consume cloud-services credits; unsupported PUT/GET — [Snowflake SQL API](https://docs.snowflake.com/en/developer-guide/sql-api/intro)
- DAB default auth provider is "Unauthenticated" (assumes trusted front end) — [DAB overview](https://learn.microsoft.com/en-us/azure/data-api-builder/overview)
- Tinybird self-managed: no HA in initial single-node deployment, manual upgrades — [Tinybird blog tb infra](https://www.tinybird.co/blog/2025-03-21-tb-infra); [Tinybird self-managed](https://www.tinybird.co/docs/forward/core-concepts/self-managed)

### Inferences
- Any architecture exposing StarRocks HTTP SQL API directly to consumers would leak DB credentials and permit arbitrary SELECTs; it must sit behind a gateway that terminates TLS, maps consumer → engine role, and enforces row/byte caps using the `statistics` object.
- Secrets-at-rest (where each tool stores DB connection strings/consumer secrets) was not documented in sources read for any product; DAB supports env-var substitution in config (prior knowledge, unverified).

### Gaps
- No CVE search performed for Fusio, Hasura, DAB, WSO2 MI, PostgREST in this session.
- Fusio secret storage and WSO2 MI datasource password encryption (secure vault) not verified.
