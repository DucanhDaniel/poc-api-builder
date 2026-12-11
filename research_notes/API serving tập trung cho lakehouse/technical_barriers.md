# Technical barriers to serving lakehouse/OLAP data directly via managed APIs, and the established patterns

Scope note: research done 2026-12-09 with ~18 search/fetch calls. Engine docs cited are the "latest" pages at fetch time (StarRocks docs = 4.1 line). Many vendor/engineering-blog numbers are older (2017-2022) and are flagged. Context: user runs on-prem StarRocks + HDFS/Iceberg, with a FastAPI data API (Keycloak, Redis quotas, cursor pagination, StarRocks resource groups).

## 1. OLAP/lakehouse engines vs API workloads: concurrency and latency limits

### Takeaway
OLAP/lakehouse engines are built for few, heavy, parallel scans; their admission control is measured in tens of concurrent queries per cluster (Snowflake default 8 per cluster, Databricks ~10 per cluster, Starburst Galaxy 40, Shopify capped Trino at 60), whereas public APIs need hundreds to thousands of QPS with p99 in tens of ms. Engines have added point-lookup fast paths (StarRocks short-circuit on row-store PK tables, Doris equivalent), but these are narrow, Beta/restricted, and not a general substitute for a serving store.

### Cited Findings
**StarRocks**
- Hybrid row-column storage (needed for short-circuit point lookups) introduced in v3.2.3, marked **Beta**; requires a Primary Key table with `"store_type" = "column_with_row"`, FE config `enable_experimental_rowstore`, session var `enable_short_circuit = true`, and a WHERE clause covering **all** primary-key columns with `=`/`IN`; EXPLAIN shows `Short Circuit Scan: true`. Hidden `__row` column ≤ 1 MB. — [StarRocks docs: Hybrid row-column storage](https://docs.starrocks.io/docs/table_design/hybrid_table/)
- Limitations of short-circuit: **not supported in shared-data clusters**; writes at the apply stage can block point queries (docs recommend using it after scheduled batch loads); storage grows significantly (data stored twice); load time/resources increase; docs say performance "may not match mature OLTP databases"; no column-mode partial updates. The doc cites **no QPS/latency figures**. — [StarRocks docs: Hybrid table](https://docs.starrocks.io/docs/table_design/hybrid_table/)
- Query queues: introduced v2.5, **disabled by default**; `enable_query_queue_select` off by default; `query_queue_concurrency_limit` default 0 (= unlimited); `query_queue_max_queued_queries` default 1024 (excess rejected); `query_queue_pending_timeout_second` default 300 s. Slot-based queue v2 from v3.3; `enable_query_queue_v2` default false in 3.3–4.0, true from 4.1. — [StarRocks docs: Query queues](https://docs.starrocks.io/docs/administration/management/resource_management/query_queues/)
- Resource-group-level queues from v3.1.4 (`enable_group_level_query_queue`). Resource group `concurrency_limit` and `max_cpu_cores` default 0 (no limit). If group-level queuing is off, a query over `concurrency_limit` **fails** with "Exceed concurrency limit" instead of waiting (relevant: API must translate to 429/503 + retry). — [StarRocks docs: Query queues](https://docs.starrocks.io/docs/administration/management/resource_management/query_queues/)

**Apache Doris / SelectDB (same lineage as StarRocks, for comparison)**
- SelectDB claims ~100,000 QPS with average latency within 5 ms "under an ideal configuration (e.g., 96-core nodes)" for high-concurrency point queries (vendor claim). — [Alibaba Cloud SelectDB: High-concurrency point queries](https://www.alibabacloud.com/help/en/selectdb/high-concurrency-point-query-optimization)
- Doris docs describe short-circuit PK equality lookups at "tens of thousands of QPS", dependent on row width, row-cache hit rate, and number of FE observers. — [Apache Doris: High-concurrency point query](https://doris.apache.org/docs/4.x/query-acceleration/high-concurrent-point-query/)

**Snowflake**
- `MAX_CONCURRENCY_LEVEL` default **8** per cluster; excess queries queue; `STATEMENT_QUEUED_TIMEOUT_IN_SECONDS` cancels queued queries; multi-cluster warehouses add clusters (single cluster by default). — [Snowflake: Limiting concurrently running queries](https://docs.snowflake.com/en/user-guide/performance-query-warehouse-max-concurrency); [Snowflake: Reducing queues](https://docs.snowflake.com/en/user-guide/performance-query-warehouse-queue); [Snowflake: Multi-cluster warehouses](https://docs.snowflake.com/en/user-guide/warehouses-multicluster)

**Databricks SQL**
- Databricks recommends **one cluster per 10 concurrent queries** for classic/pro warehouses; queries queue when all clusters are at capacity or the warehouse is STARTING; a warehouse is always upscaled if a query waits 5 minutes; max queue 1,000 queries; watch "Peak Queued Queries". Serverless autoscaler provisions faster. — [Databricks: SQL warehouse sizing, scaling, and queuing behavior](https://docs.databricks.com/aws/en/compute/sql-warehouse/warehouse-behavior.html)
- Community forum: a Databricks employee stated "10 is a limit as of now" (older, forum-level; docs frame it as sizing guidance, not hard cap). — [Databricks Community thread](https://community.databricks.com/t5/data-engineering/data-bricks-sql-is-allowing-10-queries-only/td-p/21173)

**Trino / Starburst**
- Shopify capped Trino root resource group `hardConcurrencyLimit` at **60** to reduce coordinator lock contention ("balancing act" between utilization and running too many). — [Shopify Engineering: Faster Trino query execution](https://shopify.engineering/faster-trino-query-execution-infrastructure)
- Trino `task.concurrency` default 16; docs advise lower values for clusters running many concurrent queries. — [Trino docs: Task properties](https://trino.io/docs/current/admin/properties-task.html)
- Starburst Galaxy (managed Trino) documents a rate limit of **150 query submissions/s per cluster** and **40 concurrent queries** before queuing (vendor-managed limit, not OSS ceiling). — [Starburst Galaxy: Rate limits](https://docs.starburst.io/starburst-galaxy/cluster-administration/rate-limits.html)
- No authoritative QPS ceiling for OSS Trino found; Trino's single coordinator does planning for every query, so short-query QPS is coordinator-bound (see Gaps).

**ClickHouse**
- OSS ClickHouse does not limit concurrent queries by default (`max_concurrent_queries` = 0); ClickHouse Cloud sets `max_concurrent_queries_for_all_users` = 1000. ClickHouse claims analytical queries at <10 ms and >10,000 QPS when well-designed. — [ClickHouse FAQ: What makes high concurrency possible](https://clickhouse.com/docs/resources/support-center/knowledge-base/general-faqs/concurrency)
- ClickHouse guidance: set admission limits from per-replica load tests so each server stays below the point where p99 rises sharply. — [ClickHouse: High-concurrency sizing for user-facing analytics](https://clickhouse.com/resources/engineering/high-concurrency-sizing-user-analytics)
- Altinity benchmark (older, pre-2022 – flag): "ClickHouse is not a key-value store"; ~4K point lookups/s on MergeTree with data in filesystem cache, up to ~10K/s using Dictionary or Join engine; older default of 100 concurrent queries. — [Altinity: ClickHouse in the Storm, part 1](https://altinity.com/blog/clickhouse-in-the-storm-part-1)

**Purpose-built serving engines (for contrast)**
- Apache Pinot: LinkedIn uses it for "Who Viewed Your Profile" and 50+ user-facing apps, **250K+ QPS**; feed personalization <50 ms at 20,000+ QPS. Uber: 100+ use cases, 500+ production tables. — [Apache Pinot use cases](https://pinot.apache.org/use-cases/) (project marketing)
- Uber (2020): per-region Pinot QPS grew 30x to "thousands of QPS". — [Uber Engineering: Operating Apache Pinot](https://www.uber.com/blog/operating-apache-pinot/) (2020, older)
- LinkedIn 2019: Pinot sustained 1,000s of QPS at 10s-100s of ms. — [LinkedIn Engineering: Pinot joins Apache incubator](https://engineering.linkedin.com/blog/2019/03/pinot-joins-apache-incubator) (2019, older)

### Inferences
- Order-of-magnitude gap: warehouse/lakehouse admission control is designed around ~8-60 concurrent queries per cluster; user-facing serving systems (Pinot, KV stores) are designed around 10^3-10^5 QPS. An API that forwards each request to the engine inherits the engine's concurrency ceiling, so N external consumers × retry behavior can saturate it quickly.
- For the user's stack: StarRocks query queues and resource-group concurrency limits are off/unlimited by default; they must be explicitly enabled, and group-level limits without group-level queuing cause hard failures that the API layer must map to 429/503 with Retry-After.
- StarRocks short-circuit point lookups are only viable for internal PK tables in shared-nothing mode, not for Iceberg external catalog tables on HDFS (external tables are scanned as files). So "point lookup" API endpoints over Iceberg data imply materializing into a StarRocks PK table (or another serving store).
- Each query also pays FE planning cost (parse/analyze/optimize) — prepared statements/plan caching reduce this, but this was not verified in sources for StarRocks.

### Gaps
- No published StarRocks QPS/latency benchmark for short-circuit point queries found (docs give none).
- No authoritative QPS ceiling for OSS Trino coordinator; only Starburst's managed limits and Shopify's config.
- Did not verify StarRocks prepared-statement / plan-cache support or numbers.

## 2. Pagination on columnar engines

### Takeaway
OFFSET pagination forces the engine to compute and discard all preceding rows on every page (and each page re-runs the full query, since OLAP engines keep no server-side cursor across requests); exact COUNT(*) totals require a full pass. Keyset/cursor pagination with a deterministic, unique sort key bounds per-page work, but on changing data consistency requires pinning a snapshot — something Iceberg can offer via snapshot IDs/time travel, but native StarRocks internal tables cannot across separate queries.

### Cited Findings
- OFFSET: the database must scan and discard all rows up to the offset; page 1,000 at 20 rows/page processes 20,000 rows to return 20. — [Use The Index, Luke: No offset](https://use-the-index-luke.com/no-offset)
- Keyset pagination fetches a fixed-size set per iteration; requires a deterministic sort with a tiebreaker (typically the primary key); cannot jump to arbitrary pages; most tools lack convenient keyset support. — [GitLab: Pagination guidelines](https://docs.gitlab.com/development/database/pagination_guidelines/); [jOOQ blog: Why most programmers get pagination wrong](https://blog.jooq.org/why-most-programmers-get-pagination-wrong/)
- Exact page totals require running the query over all rows; large sites (Google, Twitter, Facebook, Reddit) don't show total page counts for this reason. — [GitLab: Pagination guidelines](https://docs.gitlab.com/development/database/pagination_guidelines/)
- Snapshot-consistent paging pattern: CockroachDB combines keyset queries with `AS OF SYSTEM TIME` so all pages read the same snapshot (row-store example of the pattern). — [CockroachDB docs: Paginate results](https://www.cockroachlabs.com/docs/stable/pagination)
- Unity Catalog: time-travel queries fail on tables with active ABAC row-filter/mask policies — i.e., snapshot-pinned paging can conflict with fine-grained security on some platforms. — [Databricks: Row filter and column mask requirements/limitations](https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/requirements)

### Inferences
- In columnar MPP engines, `ORDER BY ... LIMIT n OFFSET m` is executed as a distributed Top-N of size m+n on every node, then merged — so cost grows linearly with page depth and memory with m+n; deep pages over large tables are effectively full scans + sorts. Keyset with a `WHERE (sort_key, pk) > (:last)` predicate lets partition/zone-map pruning cut scans if the sort key aligns with the table's sort/partition key; otherwise every page still scans the full table (filtering is cheap, but scanning is not). This is the main difference from B-tree OLTP stores where keyset is O(page size). (Reasoned from engine design; not from a fetched source.)
- For the user's design (cursor pagination on StarRocks): cursors should encode (sort key, PK tiebreaker, and ideally an Iceberg snapshot ID or a load-batch version) so later pages are consistent while new data lands. For StarRocks internal tables there is no cross-query snapshot pinning, so consistency must come from append-only/versioned tables or from materializing the result set (export/caching) on first request.
- Avoid exact `total_count` by default; offer `has_more` (fetch limit+1) or an approximate count / separate on-demand count endpoint.

### Gaps
- Did not retrieve StarRocks/Trino docs on OFFSET execution or Iceberg time-travel syntax in StarRocks (`FOR VERSION AS OF` / `FOR TIMESTAMP AS OF`) and its supported versions — needs verification.
- No benchmark found quantifying OFFSET vs keyset cost on columnar engines specifically.

## 3. Quota by data volume (rows/bytes rather than requests)

### Takeaway
API gateways meter what they can see before forwarding — requests, and at most response bytes — while the real cost driver (rows/bytes scanned, CPU-seconds) is only known by the engine, mostly after (or during) execution. Engines expose post-hoc metrics (StarRocks audit log scanRows/scanBytes/cpuCostNs; BigQuery bytes processed) and in-flight kill limits (StarRocks big_query_* limits), but pre-execution estimates are approximate (BigQuery dry run is the most mature) and even disabled under row-level security.

### Cited Findings
- StarRocks resource-group `big_query_scan_rows_limit` and `big_query_cpu_second_limit`: per-BE limits, default 0 (disabled); a query exceeding them is killed with an error like "exceed big query scan_rows limit". Doc example: CPU 100 s, 100,000 scan rows. `big_query_mem_limit` also exists; effective per-BE memory cap is the min of query_mem_limit, big_query_mem_limit and parent trackers. — [StarRocks docs: Resource group](https://docs.starrocks.io/docs/administration/management/resource_management/resource_group); [StarRocks docs: Monitor and manage big queries](https://docs.starrocks.io/docs/administration/management/monitor_manage_big_queries/); [StarRocks docs: Query queues](https://docs.starrocks.io/docs/administration/management/resource_management/query_queues/)
- StarRocks audit logs in `fe/log/fe.audit.log` record scanRows, scanBytes, returnRows, cpuCostNs per query; AuditLoader can load them into a table; field set varies by version; `fe.big_query.log` adds CPU/scan-bytes/scan-rows threshold fields. — [StarRocks docs: Audit loader](https://docs.starrocks.io/docs/administration/management/audit_loader/); [StarRocks docs: Logs](https://docs.starrocks.io/docs/administration/management/logs/)
- BigQuery dry run (`dryRun=true`) returns `totalBytesProcessed` immediately without running; for tables with row-level security, **dry runs always return 0 bytes** (to prevent side channels); custom daily query quotas per project/user stop queries once reached. — [BigQuery: Dry run query](https://docs.cloud.google.com/bigquery/docs/samples/bigquery-query-dry-run); [BigQuery: Estimate and control costs](https://docs.cloud.google.com/bigquery/docs/best-practices-costs)
- Wix's serving layer over ClickHouse enforces row-count caps, short default timeouts with hard limits, and complexity limits on nested aggregations/filter depth (governance by query shape, not by bytes). — [Wix Engineering: Data to production – bridging Iceberg and live microservices](https://www.wix.engineering/post/data-to-production-bridging-the-gap-between-iceberg-and-live-microservices)

### Inferences
- Practical design for the user's stack: (a) pre-execution guardrails by query shape (mandatory partition filter, max date range, max LIMIT, allowed columns) since cost cannot be known exactly up-front; (b) in-flight hard limits via StarRocks resource group big_query_* per consumer tier (map consumer → StarRocks user → resource group classifier); (c) post-hoc metering by joining API request IDs to audit-log scanRows/scanBytes (e.g., tag queries with a comment or session var carrying the request ID) and debiting a Redis/Postgres "rows/bytes" budget — i.e., quota enforcement is eventually-consistent, deducted after the fact, which allows a one-request overshoot.
- Returned rows (returnRows) is easy to meter at the API layer and is what consumers perceive; scanned bytes is what costs the platform. Charging by returned rows creates incentives for consumers to send selective-but-expensive queries; pre-defined endpoints with pruned filters mitigate this.
- `EXPLAIN` cardinality estimates in StarRocks could serve as a rough pre-check, but accuracy depends on statistics freshness, especially for external Iceberg tables (not verified).

### Gaps
- No source found on StarRocks EXPLAIN/`EXPLAIN COSTS` estimate accuracy usable as a pre-check.
- Did not verify BigQuery `maximum_bytes_billed` behavior or Snowflake resource monitors/credit quotas from primary docs.
- No source found on API gateways (Kong/Apigee/etc.) supporting row/byte-based quotas natively; claim that gateways count requests is general knowledge, not sourced here.

## 4. Multi-tenant security (RLS/CLS, identity mapping, secret storage)

### Takeaway
Engines provide RLS/CLS (StarRocks via Ranger since 3.1.9; Unity Catalog row filters/masks; Ranger for Hive/Impala/Trino), but they authorize engine identities, not thousands of external API consumers; masks/filters have performance cost and feature limitations (time travel, sharing, clones). The common pattern is an API layer that authenticates consumers (OAuth2/API keys), maps them to a small set of engine roles/users, and injects tenant predicates — with keys stored only as hashes.

### Cited Findings
- StarRocks supports access control via Apache Ranger from **v3.1.9**, including masking policies and row-level filter policies; internal tables via a StarRocks Ranger service; external catalogs can reuse external services (e.g., Hive service). Limitations: Ranger servers using Kerberos auth not supported; JavaScript-evaluated policy conditions not supported (treated as satisfied on FE — dangerous). Doc does not state whether masking/row filters apply to external (Iceberg) catalogs. — [StarRocks docs: Manage permissions with Apache Ranger](https://docs.starrocks.io/docs/administration/user_privs/authorization/ranger_plugin/)
- Ranger row filtering and column masking originated for Hive (Ranger 0.6); Impala row filtering depends on column masking being enabled. — [Apache Ranger wiki](https://cwiki.apache.org/confluence/spaces/RANGER/pages/65868896/Row-level+filtering+and+column-masking+using+Apache+Ranger+policies+in+Apache+Hive); [Cloudera: Impala row-level filtering](https://docs.cloudera.com/runtime/7.3.4/impala-secure/topics/impala-row-level-filtering.html)
- Unity Catalog row filters/column masks: UDF executes per row (filters) or per value (masks), so complexity directly affects query speed; predicate pushdown weakened across the policy boundary; cannot be applied to views; time travel fails on tables with active ABAC policies; tables with table-level filters/masks cannot be shared via Delta Sharing; multiple distinct filters/masks on same user+column → error. — [Databricks: Performance considerations for row filter/column mask policies](https://docs.databricks.com/gcp/en/data-governance/unity-catalog/abac/performance); [Databricks: ABAC requirements and limitations](https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/requirements); [Databricks: Row filters and column masks](https://docs.databricks.com/aws/tables/row-and-column-filters)
- Wix serving layer: rejects direct SQL access for microservices as "too dangerous" (coupling, SQL injection, inefficient queries degrading the cluster); clients send a Protobuf-defined structured query compiled to ClickHouse SQL; user input bound as parameters; table exposure requires review. — [Wix Engineering](https://www.wix.engineering/post/data-to-production-bridging-the-gap-between-iceberg-and-live-microservices)
- API key storage: high-entropy random keys hashed with SHA-256 (or HMAC-SHA256 with a server-side secret) before storage; fast hashes are fine because keys aren't low-entropy passwords (bcrypt cost 12 ≈ 300 ms per verification vs ~1 µs SHA-256); store a non-secret prefix in plaintext for lookup/identification and secret scanning. — [Zuplo: How to implement API key authentication](https://zuplo.com/learning-center/how-to-implement-api-key-authentication); [SSOJet: HMAC-SHA256 vs bcrypt](https://ssojet.com/dev-guides/hmac-sha256-vs-bcrypt)
- OWASP: fast hashes such as SHA-256 are unsuitable for **passwords** (low entropy) — the distinction that justifies SHA-256 for random API keys. — [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)
- Dissent: some projects use bcrypt for API keys (with SHA-256 only for legacy migration); some guides recommend HMAC with a pepper over bare SHA-256. — [knowledgelib: API key management patterns](https://knowledgelib.io/software/patterns/api-key-management/2026)

### Inferences
- Identity mapping trade-off: one engine user per external consumer gives native RLS/audit but explodes users/policies (and Ranger policy sync), while a pooled service account per tier requires the API to inject tenant predicates and pass the consumer ID into query tags for audit. Most practitioner designs (e.g., Wix) use pooled identities + structured query DSL rather than per-consumer engine accounts.
- For the user: Keycloak → consumer ID → (StarRocks user/role per tier, resource group per tier) + API-injected row predicates is consistent with the pattern; if Ranger RLS is used, verify it applies to Iceberg external catalogs before relying on it, and avoid JS conditions.
- Row-filter UDFs/masks can defeat partition pruning; prefer tenant predicates on partition/sort keys.

### Gaps
- Did not verify Trino native (non-Ranger) row filter/mask support via its file-based access control or Ranger plugin docs.
- Did not find GitHub's primary documentation on token formats (prefix + checksum) — only secondary mentions.

## 5. Large exports: async patterns

### Takeaway
Bulk results should not flow through a paginated JSON API: the established pattern is async job → engine writes files to object storage/HDFS (StarRocks INSERT INTO FILES, Snowflake COPY INTO/UNLOAD) → client downloads via short-lived pre-signed URLs (or a columnar protocol like Arrow Flight SQL / Delta Sharing), with status polling or webhook callback.

### Cited Findings
- StarRocks `INSERT INTO FILES` (from v3.2) unloads query results to remote storage incl. HDFS; by default splits into multiple files of 1 GB each (`target_max_file_size`); does not write to local filesystems. Older `EXPORT` statement also writes CSV to HDFS/object storage. — [StarRocks docs: Unload data using INSERT INTO FILES](https://docs.starrocks.io/docs/unloading/unload_using_insert_into_files); [StarRocks docs: Data unloading](https://docs.starrocks.io/docs/unloading/)
- StarRocks Arrow Flight SQL added in **v3.5.1**; best-practices doc reports **3×–9× faster raw fetch** and **19×–97× faster end-to-end to a pandas DataFrame** vs the MySQL protocol on the same hardware, with gains depending on rows/columns/client code. — [StarRocks docs: Arrow Flight SQL](https://docs.starrocks.io/docs/unloading/arrow_flight/); [StarRocks docs: Arrow Flight SQL best practices](https://docs.starrocks.io/docs/unloading/arrow_flight_best_practices/)
- Apache Doris reports ~10x faster transfer with Arrow Flight SQL vs MySQL protocol. — [Apache Doris blog: Arrow Flight SQL for 10x faster data transfer](https://doris.apache.org/blog/arrow-flight-sql-in-apache-doris-for-10x-faster-data-transfer/)
- Delta Sharing: REST protocol with bearer-token auth (RFC 6750); server returns short-lived pre-signed URLs so recipients read Parquet files directly from storage (server doesn't stream data); provider sets token lifetime (0 = never expires — anti-pattern); token rotation documented. — [Delta Sharing PROTOCOL.md](https://github.com/delta-io/delta-sharing/blob/main/PROTOCOL.md); [Databricks: Security best practices for Delta Sharing](https://databricks.com/blog/2022/08/01/security-best-practices-for-delta-sharing.html) (2022); [Databricks: Read data shared with bearer tokens](https://docs.databricks.com/aws/en/delta-sharing/read-data-open)
- Delta Sharing at scale is described in a VLDB 2025 industry paper (Puttaswamy et al.). — [PVLDB vol.18 p5197](https://www.vldb.org/pvldb/vol18/p5197-puttaswamy.pdf) (not read in full)

### Inferences
- For the user's on-prem HDFS: pre-signed URLs are an S3 concept; on HDFS the equivalent is either an S3-compatible gateway (e.g., MinIO/Ozone S3) or the API serving files via a signed, expiring download endpoint (HMAC token in URL). Export jobs should be quota-debited by scanned/written bytes and run in a separate low-priority StarRocks resource group.
- Arrow Flight SQL exposes a SQL endpoint directly — good for trusted internal analytics clients, but for external consumers it bypasses the API's query-shape governance unless fronted by a proxy that authenticates and restricts statements.
- Export jobs also solve consistent pagination: snapshot once into files, let the consumer page through files.

### Gaps
- No published HDFS export throughput numbers for INSERT INTO FILES.
- Did not verify whether StarRocks Arrow Flight SQL supports per-user auth integration beyond StarRocks native users.
- Did not fetch Snowflake/Databricks UNLOAD-to-presigned-URL docs specifically.

## 6. Serving layers: pushing data to dedicated stores for API serving

### Takeaway
Large companies consistently separate the analytical store from the serving store: batch/stream outputs are bulk-loaded into read-optimized KV or real-time OLAP systems (LinkedIn Voldemort→Venice and Pinot, Airbnb Mussel, Pinterest Terrapin, Netflix offline→online, Lyft/DoorDash feature stores, Wix Iceberg→ClickHouse), and APIs query those, not the warehouse.

### Cited Findings
- LinkedIn Voldemort Read-Only: MapReduce builds partitioned indexes offline, then bulk-swaps into online serving (FAST 2012 paper — older). — [Sumbaly et al., USENIX FAST'12](https://www.usenix.org/legacy/event/fast/tech/full_papers/Sumbaly.pdf)
- LinkedIn Venice: KV platform for serving derived data, read-heavy, with "hybrid" batch+stream ingestion (2017-2022 posts). — [LinkedIn: Venice Hybrid](https://engineering.linkedin.com/blog/2017/12/venice-hybrid--doing-lambda-better); [LinkedIn: Large fanout in Venice](https://engineering.linkedin.com/blog/2022/supporting-large-fanout-use-cases-at-scale-in-venice)
- LinkedIn Pinot: 250K+ QPS for user-facing analytics (see §1). — [Apache Pinot use cases](https://pinot.apache.org/use-cases/)
- Uber: Pinot for Eats Restaurant Manager (customer-facing analytics) and backend real-time analytics; thousands of QPS per region (2020). — [Uber: Operating Apache Pinot](https://www.uber.com/blog/operating-apache-pinot/)
- Airbnb Mussel v2: derived-data KV store bridging offline and online, scalable bulk load + single-digit ms reads, used for fraud detection, recommendations, pricing. — [Airbnb Tech: Building a next-generation key-value store](https://airbnb.tech/infrastructure/building-a-next-generation-key-value-store-at-airbnb/)
- Pinterest Terrapin: low-latency random KV access over immutable, fully regenerated batch datasets (older, ~2015). — [Pinterest Engineering: Open-sourcing Terrapin](https://medium.com/pinterest-engineering/open-sourcing-terrapin-a-serving-system-for-batch-generated-data-7aa2f38c4472)
- Netflix: moving terabytes from offline data systems to online serving via a KV abstraction. — [InfoQ: Netflix data offline→online](https://infoq.com/presentations/netflix-data-offline-online/)
- Lyft feature store online layer: DynamoDB + multi-tier cache; DoorDash: Apache Kvrocks (RESP over RocksDB). — [ZenML MLOps DB: Lyft LyftLearn feature store](https://www.zenml.io/mlops-database/lyft-lyftlearn-feature-store-feature-store-platform-for-batch-streaming-and-on-demand-ml-features-at-scale-using-spark-s); [DoorDash Engineering](https://careersatdoordash.com/?p=15906)
- Wix: Iceberg (petabytes on S3) → Airflow pipelines (Overwrite / Upsert with watermark / Partition Replace) → ClickHouse; JSON/Protobuf query DSL; safety checks (abort on empty staging, fail if Trino vs ClickHouse row counts differ); deterministic query IDs for idempotency; no latency/QPS numbers published. — [Wix Engineering](https://www.wix.engineering/post/data-to-production-bridging-the-gap-between-iceberg-and-live-microservices)
- Vendor view (SingleStore, biased): ad platforms end up running many databases ("serving layer sprawl") because warehouses are too slow/expensive for low-latency serving. — [SingleStore blog](https://www.singlestore.com/blog/adtech-serving-layer-sprawl)

### Inferences
- The common architecture is CQRS-like: lakehouse = system of record/compute; serving stores = query-specific read models materialized per API use case; the API layer only hits the read model. In the user's on-prem setting, StarRocks itself can play the serving role if data is materialized from Iceberg into internal PK tables / async materialized views (sharing one cluster for both ad-hoc and serving needs resource-group isolation), with Redis for hot-key caching.
- Cost of the pattern: duplicate storage, pipelines to maintain, freshness lag, and reconciliation checks (Wix's row-count check is a cheap example).

### Gaps
- Did not fetch primary sources for Netflix and DoorDash posts (only summaries); DoorDash link is a redirect-style URL.
- No 2024-2026 first-party benchmark on StarRocks used as a public API serving layer.

## 7. Freshness vs cost vs consistency trade-offs

### Takeaway
Every layer added for serving (materialized tables, caches, serving stores, export snapshots) buys latency and concurrency at the cost of freshness and duplicated storage; the direct-query path is freshest but most expensive and least predictable. Practitioners pick per-endpoint: batch-refreshed read models for most APIs, near-real-time stores (Pinot/Venice hybrid, StarRocks PK upserts) only where freshness is a product requirement.

### Cited Findings
- StarRocks short-circuit point queries suffer during ingestion (apply-stage writes block them); docs recommend use after scheduled batch loads — an explicit freshness-vs-latency trade-off. — [StarRocks docs: Hybrid table](https://docs.starrocks.io/docs/table_design/hybrid_table/)
- LinkedIn Venice Hybrid combines batch and streaming writes to serve fresher derived data (a "Lambda done better"). — [LinkedIn: Venice Hybrid](https://engineering.linkedin.com/blog/2017/12/venice-hybrid--doing-lambda-better)
- Uber's Pinot real-time requirements: data freshness and real-time query latency for backend analytics. — [Uber: Operating Apache Pinot](https://www.uber.com/blog/operating-apache-pinot/)
- Wix uses watermark-based upserts and partition replace with catch-up mode; freshness bounded by Airflow schedule. — [Wix Engineering](https://www.wix.engineering/post/data-to-production-bridging-the-gap-between-iceberg-and-live-microservices)
- Databricks warehouses keep enough clusters for peak load over the last 15 minutes and upscale after 5-minute queue waits — elastic capacity costs money and reacts in minutes, not milliseconds. — [Databricks: Warehouse behavior](https://docs.databricks.com/aws/en/compute/sql-warehouse/warehouse-behavior.html)

### Inferences
- A useful framing for the user's report: per-endpoint "freshness SLA" (e.g., T+1 batch, 15-min micro-batch, near-real-time) determines the serving path: direct StarRocks-over-Iceberg (fresh as last Iceberg commit, expensive, low concurrency) → StarRocks async MV / internal PK table (minutes lag, high concurrency, short-circuit possible) → Redis cache (seconds-minutes TTL, cheapest, eventual) → async export snapshot (point-in-time consistent, bulk).
- Consistency: caching and multi-page reads need versioning (snapshot ID / load batch ID in cache keys and cursors) so a consumer never mixes two data versions in one logical result.

### Gaps
- No quantitative cost comparisons (e.g., $/1M API calls direct-query vs serving store) found from primary sources.
- Did not find academic HTAP survey material in this pass (e.g., on separating OLAP from serving); not covered.
