# Changelog

## 0.0.4
  * Stop discovery before fetching datastore details when more datastores are selected than the optional `SINGER_MAX_DISCOVERED_STREAMS` environment variable allows.

## 0.0.3
  * Preserve distinct BICC rows that share a declared primary key.
  * Fail sync on BICC extraction errors instead of silently skipping streams.

## 0.0.2
  * Fixed BICC extraction to read all files from each run instead of only the last file, preventing missing records in multi-file extracts.

## 0.0.1
  * Initial Commit
