# Resource ownership and background execution

## Session files

Every upload has a stable resource ID within a session. The content is an ordinary file at `OURO_HOME/resources/<session_id>/<resource_id>`. A session owns its directory. Two identical uploads occupy separate files even when their display names match. SQLite stores the display name, media type, creation time and internal visibility. The filesystem supplies the current length and content.

The welcome draft reserves a session ID. Uploads under this identity occupy their final paths and have rows in `prepared_resources`. The draft stays outside the session catalog until the first input succeeds. Admission promotes the selected references into `session_resources` in the session creation transaction. Failure leaves the draft available for retry. The host releases prepared resources according to its draft retention policy. For an established session, an expected history epoch prevents a delayed upload from attaching to a different history.

## File access and cleanup

The CLI and terminal accept regular files up to 100 MiB. A successful upload publishes a single file with its ownership record. The initial source path and the session path are independent. Listing and exporting a resource use its current filesystem state. Opening a resource by ID requires the owning session. Read, Edit, Write, Shell, MCP and plugin tools use normal filesystem paths and the same authorization rules as for other files.

Explicit removal requires an idle session and an unused resource. Message references, pending or held inputs and retained tool outcomes keep their files alive. Removing a resource deletes that session's file. Recycling a tree moves its session directories under `trash/sessions/<trash_id>/resources/` and retains its database records. Rollback restores the directories to their owners. A branch or delegated session receives its own files at creation or delivery. Editing or recycling the source leaves each recipient's bytes intact.

## Model input and transfer

The attachment receipt and optional user body form one input frame. Each model request resolves uploads from the current session directory. Workspace references are observed at consumption. Captured workspace media and inline tool observations become session-owned internal files with the corresponding durable message or outcome. They participate in transfer, branching and reference checks. A retry of outcome persistence uses the observed result. The attachment picker lists user uploads.

ZIP export writes one entry per selected resource and records the size and SHA-256 digest of the bytes it streams. Import verifies each selected entry before publication. Ordinary reads and single-file exports use the file directly.

## Execution ownership

`OuroEngine` owns the scheduler, worker tasks, extension lifetime and recovery. A session wakeup represents work to inspect. The queue coalesces wakeups and the ledger owns accepted inputs. A worker drives one attempt with a capability snapshot and cancellation scope. A parent waiting on a child yields its worker. Child completion reconciles the parent through the same scheduler. Task settlement links each claimed occurrence to its execution.

The event bus registers a listener and captures session state, in-flight text, reasoning and tool activity on the engine loop. The shared server sends the snapshot first and forwards live deltas as they arrive. Detaching a window releases its listener. Explicit abort signals the attempt, records the request and settles unfinished work. Worker shutdown cancels and joins workers before releasing plugin and storage resources. Startup recovery uses committed tool starts and outcomes to distinguish unstarted calls, uncertain effects and completed work.

## Verification

- [Upload projection and media capacity](../../tests/app/test_media.py)
- [Native tools and subsequent requests](../../tests/app/test_engine_extensions.py)
- [Session ownership and ZIP publication](../../tests/storage/test_archive.py)
- [Resource commands](../../tests/cli/test_resource_commands.py)
- [Scheduling and recovery](../../tests/app/test_engine_lifecycle.py)
- [Concurrent engine clients](../../tests/server/test_engine_server.py)
