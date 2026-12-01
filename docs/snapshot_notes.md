# Snapshot implementation boundaries

Version 0.1 targets Linux with Python 3.12+, SQLite, and libc/kernel/filesystem support for `renameat2(RENAME_NOREPLACE)`. It has no third-party Python dependencies. An unsupported no-overwrite rename fails; it does not fall back to a rename that could replace a directory.

Capture uses explicit relative include paths. Directory includes recurse; selecting a file includes its parent directories without capturing siblings. It rejects symlinks and special files, and opens every path component using directory descriptors and `O_NOFOLLOW`. Selected store hard links are also rejected. The database must be outside the protected workspace. This separates workspace loss from store loss; it is not a remote backup or a guarantee that both cannot be lost together.

Selected regular-file bytes, empty directories, relative paths and regular-file permission bits (`0777`) are retained. Ownership, timestamps, directory modes, ACLs, extended attributes, hard-link relationships and filesystem sparse allocation are not retained. Restored directories use private permissions. A caller can select secrets; the utility does not automatically recognize or redact secrets. Review explicit includes before sharing a store or archive.

The prototype limits capture and restore to 10,000 file/directory entries, 64 MiB per file and 256 MiB of total regular-file bytes. Relative paths allow at most 64 components and 255 UTF-8 bytes per name. It buffers selected bytes in memory. It is intended for small source trees and synthetic evaluation, not large-data backup.

Capture compares file metadata before/after reading and compares the selected inventory after capture. This catches ordinary changes during capture, but cannot freeze a concurrently modified filesystem. Stop writers before snapshotting when consistency across multiple files matters. A filesystem snapshot facility or cooperative application quiescence is needed for a stronger point-in-time guarantee.

SQLite publishes the manifest, state reference and new blobs in one transaction. Verify checks canonical manifest encoding, identity, state content hashes and validated state history, file content hashes/sizes and path consistency. These hashes detect accidental corruption and simple tampering without recomputed hashes. They are not digital signatures: someone able to replace both data and hashes can forge a coherent store. Use a trusted local filesystem; no remote-filesystem, sudden-power-loss or hardware durability claim has been measured by this prototype.

Restore reads a coherent database view, creates a private sibling staging directory, writes and reads back each file, flushes files/directories, and atomically publishes the directory without replacing any existing destination. The target must not exist, including as an empty directory or dangling symlink. Restore parent directories must already exist and have no symlink components. Destination name races are protected by `RENAME_NOREPLACE`; a hostile process able to rename parent directories or manipulate this same user's files remains outside the threat model. A process crash before publication can leave an unreferenced private staging directory. A failure flushing the parent after publication is reported as a published-but-sync-failed state instead of falsely reporting that nothing was created.

## API sources checked

- Python 3.12 `os`: https://docs.python.org/3.12/library/os.html — directory descriptors, no-follow opens, file synchronization, and rename overwrite behavior.
- Python 3.12 `pathlib`: https://docs.python.org/3.12/library/pathlib.html — explicit path components and relative-path behavior.
- Python 3.12 `ctypes`: https://docs.python.org/3.12/library/ctypes.html — C signatures and `use_errno`.
- Linux `rename(2)` manual: https://man7.org/linux/man-pages/man2/rename.2.html — `renameat2`, no-replace flag and filesystem support.
- SQLite transactions: https://www.sqlite.org/lang_transaction.html — explicit transaction boundaries and rollback behavior.

Reviewed 30 November 2026. Tests report only the runtime and scenarios actually exercised.
