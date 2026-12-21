# ADR 0012: Offload Shared Folder Binaries from MongoDB to the Storage Provider

## Status
Accepted

## Context
Flair's **Shared Folder** persists transient federated-training artifacts (metrics and pickled models) in MongoDB via the `SharedFolderFile` collection, separate from versioned **Checkpoint Commit** and **Delta Commit** storage (`StorageObject` / `IpfsObject`). Storing large binary blobs directly inside MongoDB inflates database size, degrades backup and query performance, and duplicates storage concerns outside FlairHub's configured object storage provider.

## Decisions
1. **Strict domain boundary**: The **Shared Folder** remains exclusively for separate federated-training staging and **never** participates in `Delta Commit` / `Checkpoint Commit` storage or reconstruction. `StorageObject` remains the sole system of record for versioned commit artifacts.
2. **Offload binaries to the storage provider (cross-repo FlairHub change)**: Move `SharedFolderFile` binary payloads out of MongoDB and store them via FlairHub's existing storage provider abstraction (S3-compatible storage when configured, otherwise Pinata/IPFS). Retain only metadata and the object reference (key/CID, size, content type, timestamps) in MongoDB.
3. **Preserve CLI HTTP contract**: Keep `SharedFolderHTTPAuth`'s existing HTTP interface unchanged (`GET / PUT / DELETE /files/<key>`, `GET /files/list`, and `<key>.success` flag endpoints) so `flair_cli` requires no wire-protocol changes for federated merges.

## Considered Options
- **Keep Shared Folder binaries in MongoDB**: Rejected due to document-store bloat and redundant storage management.
- **Merge Shared Folder files into commit/delta storage**: Rejected because transient federated-training staging has different lifecycle, mutability, and retention semantics than immutable versioned model history.

## Consequences
- **Positive**: Unified binary storage backend (S3/IPFS) across FlairHub, smaller MongoDB footprint, and zero breaking changes to `flair_cli`'s `SharedFolderHTTPAuth` client.
- **Cross-repo coordination**: Requires FlairHub schema and file-service handler updates (the backend repository is separate from this `flair_cli` workspace).
