# Changelog

## 0.0.6
  * Stop discovery before fetching datastore details when more datastores are selected than the optional `SINGER_MAX_DISCOVERED_STREAMS` environment variable allows.

## 0.0.5
  * Retry BICC REST/SOAP requests on a new connection when the pooled keep-alive connection was closed by Oracle while idle (e.g. between downloads of a multi-file extract), instead of failing the table. `submitRequest` is never retried.

## 0.0.4
  * Fixed an SSRF vulnerability. [#12](https://github.com/singer-io/tap-oracle-fusion/pull/12)

## 0.0.3
  * Preserve distinct BICC rows that share a declared primary key.
  * Fail sync on BICC extraction errors instead of silently skipping streams.

## 0.0.2
  * Fixed BICC extraction to read all files from each run instead of only the last file, preventing missing records in multi-file extracts.

## 0.0.1
  * Initial Commit
