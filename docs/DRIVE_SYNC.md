# P03 Drive transport and Mac mirror

The P03 API sink is the canonical production writer for source artifacts and the manifest. P03 also owns the classification index. A Google Drive Desktop mount is not a second production producer. Existing delivery-only, owner approval and writer fences remain in force; do not activate a Desktop writer while the API writer is authoritative. See `MANIFEST_CONTRACT.md`, `JEV_CLASSIFICATION.md`, and `P03_BINDING.md`.

The legacy Desktop sync utilities remain for explicitly authorized compatibility and offline fixtures. They require an explicit absolute `P03_DRIVE_SYNC_ROOT` or explicit `sync_root`; name search and shallow or recursive mount discovery are no longer used. When both are given they must resolve to the same directory. A path alone does not verify a Drive ID, parent, permissions or authorize a write. Before any separately approved use, the operator must independently match the mount to the reviewed `p03-sources` binding, verify parent and file identity, and ensure the existing manifest writer fence permits the operation. Without that evidence, stop.

`OUTPUT_MD_PATH` is the local mirror target; existing selective-mirror and receiver behavior is unchanged. Do not delete existing Obsidian notes or enable a new mirror as part of this work. State and manifest histories are retained. The `legacy/drive_api_sync` directory is historical; the active API writer is `drive_api_sink.py`.

No backfill, migration, cloud readback, scheduling, or production activation is authorized by this document. Rollback is described in `P03_BINDING.md`; retain existing artifacts and checkpoints.
