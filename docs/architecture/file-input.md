# File input and model content

A session owns one ordinary file per upload at `OURO_HOME/resources/<session_id>/<resource_id>`. SQLite records the session, resource ID, display name, media type, creation time and visibility. The directory and resource ID determine the path. File size comes from the filesystem. Identical uploads have independent identities and bytes.

## Admission and editing

The terminal reserves a session ID for a welcome draft. A prepared upload already occupies its final path. The first accepted input, its queue position, the session and the selected resource references commit together. Releasing a draft removes the unretained prepared files. Uploads for an existing session can carry the expected history epoch.

`InputFiles` validates ownership and the workspace binding of path references. Consumption commits one attachment receipt and the optional user body as an input batch. The receipt records each upload's identity and preview budget. A workspace reference selected with `@file` is observed at consumption. Its text preview or read failure belongs to the receipt. Captured reference media belongs to the session.

## Request preparation

`ContextBuilder` calls `project_uploads` for retained receipts. The resulting model input contains the local path, original name, current size and a preview or native media reference. Text previews share an 8 KiB budget per submission. `MediaProjection` checks the endpoint's modalities and encoded capacity, prunes complete historical frames when needed, then reads selected media for the provider. Pending input and unfinished tool exchanges stay together.

Read, Edit, Write, Shell, MCP and plugin tools use ordinary filesystem paths and their usual permissions. After an edit the next request observes the file on disk. The latest request description retains projected text and references to session media. Inspection reads referenced media from the session's file.

## Ownership and transfer

Branching copies the referenced files into the destination session's directory. An editable fork also copies the files required by its draft. Delegated sessions own their received files. Recycling moves the selected directories into the tree's trash record. Cleanup operates on the owning directory.

The SQLite adapter stages incoming bytes and publishes files with the corresponding rows. ZIP export streams each current file into its own entry while computing a byte count and SHA-256 digest. Import checks those values before publication. Failed replacement restores the previous directory and rolls back the database transaction.

The [archive tests](../../tests/storage/test_archive.py) cover file transfer and rollback.
