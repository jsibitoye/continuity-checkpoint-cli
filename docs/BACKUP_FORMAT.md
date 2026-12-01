# Complete-store backups

A source snapshot restores selected project files. A complete-store backup
preserves the recovery system itself: every retained snapshot, file blob, state
revision, action intent and action event. The backup can therefore recover a
project after both its original workspace and its original SQLite store are lost,
provided a backup copy survives.

The destination is an operator-selected filesystem path. A successful export
does not establish that the file is on another machine, another device or a
different failure domain. Retain and verify an independent copy appropriate to
the deployment, and test restoration from that copy.

## Operations

The Python module `continuity_checkpoint.backup` exposes:

| Function | Result |
|---|---|
| `generate_backup_key(path)` | Creates a new 32-byte random binary key with mode `0600`; returns its fingerprint and path, never its bytes |
| `export_backup(store, target, key_path=None, timeout=30.0)` | Takes a coherent SQLite online backup, verifies it, creates and reads back a new archive, optionally encrypts it, then publishes it without replacing a target |
| `verify_backup(path, key_path=None, timeout=30.0)` | Authenticates when encrypted, decodes and verifies all backed-up store records without publishing a restored store |
| `import_backup(path, target, key_path=None, timeout=30.0)` | Performs the same verification and publishes the complete recovered store at a new path |

Keyword options follow `*` in the actual API. Imports and exports refuse any
existing destination, including a dangling symlink. Parent directories must
already exist and must not use symlinks. All staging files are in private
directories; published backups and recovered stores have mode `0600`.

An export must start outside an active transaction on its connection. Other
connections may write during the SQLite online copy. If those writes repeatedly
restart the copy, its deadline prevents an unbounded wait. The exported state is
the coherent copy obtained by SQLite, not a promise to contain every write that
occurs after backup completion.

Export receipts include the exact backed-up SQLite SHA-256 and size, archive
SHA-256 and size, store identity, schema version, all table counts and logical
high-water marks. Version 2 stores use their stable `store_id`; version 1 stores
have no such identifier. The high-water marks are maximum snapshot sequence
(`rowid` for version 1), latest state revision and maximum action-event sequence.
The inventory also includes a SHA-256 over ordered validated logical metadata
and payload hashes, so a coherent record change is detected even when counts
and high-water marks remain unchanged. These fields bind maintenance operations
to the backed-up state without depending on physical SQLite page arrangement.
They are not signatures against an actor able to replace both a backup and its
verification evidence.

## Plain archive format, version 1

The archive is a ZIP with exactly two uncompressed regular-file entries:

- `manifest.json`: canonical UTF-8 JSON, at most 64 KiB.
- `store.sqlite3`: the copied SQLite database, at most 512 MiB.

The manifest declares the format name `continuity-checkpoint-backup`, version,
creation timestamp, database name/size/SHA-256 and verified store inventory. The
inventory is compared with a fresh inspection of the extracted database.

Compression, ZIP encryption, ZIP64, extra entries, duplicate names, comments,
extra fields, symlink entries and directory entries are unsupported. The fixed
end-of-directory record is checked before the ZIP parser is constructed: exactly
two entries and at most 4,096 bytes of central-directory metadata are permitted.
This bounds parser work before it allocates entry structures. Entries are streamed
to fixed local filenames; arbitrary archive paths are never extracted.

Plain archives provide corruption detection, not confidentiality or proof of
authorship. Someone able to replace a database and recompute its manifest can
construct a coherent replacement. Use a trusted backup source, independently
retained checksums or encrypted backups according to the deployment's needs.

## Encrypted envelope, version 1

Encryption requires the optional `cryptography` dependency. The implementation
uses that library's AES-256-GCM cipher and full 128-bit authentication tag. It
streams the message to keep memory bounded; it does not implement a cipher or
password derivation algorithm itself.

| Field | Bytes | Interpretation |
|---|---:|---|
| Magic/version/algorithm | 8 | `CCBK`, byte `01`, then `GCM` |
| Nonce | 12 | Fresh cryptographically random bytes for every export |
| Plaintext length | 8 | Unsigned big-endian length of the complete ZIP |
| Ciphertext | Plaintext length | AES-256-GCM encrypted ZIP |
| Authentication tag | 16 | Full GCM tag |

The complete fixed header is authenticated as associated data. Exact envelope
length, supported format and size bounds are checked before decryption. Decrypted
bytes go only to a private temporary file; no ZIP parsing, database opening or
destination publication occurs until the GCM tag validates. A wrong key, changed
header/ciphertext/tag, truncation or trailing data fails verification.

The key is exactly 32 random binary bytes. Key files must be owned by the running
user with permissions `0600` or `0400`; symlinks and nonregular inputs are rejected.
The API never returns a key's secret bytes. Keep a recoverable key copy separately
from the backup. Losing the key makes its encrypted backups unrecoverable.
Do not place the key among automatically captured source files.

A fresh random 96-bit nonce is generated for every backup. Do not modify this
format to reuse nonces. Rotate keys under the deployment's key-management policy;
this version does not provide a KMS, key rotation scheduler or password-based
encryption. Encryption does not hide the approximate backup size.

## Verification and publication

The backup copy undergoes SQLite integrity and foreign-key checks, saved state
history validation, verification of every retained snapshot and every content
blob, and action intent/receipt/event validation. Orphaned actions, invalid
sequences, inconsistent inventory, changed hashes and missing content fail the
operation. Archive output is read back and compared with the copied database's
checksum. Encrypted output is additionally decrypted and authenticated in a
verification pass before publication.

A complete file is flushed before an exclusive filesystem hard-link operation
publishes its final name. This operation cannot replace an existing target and
handles a target appearing during publication. The parent directory is then
flushed. A parent-flush failure after publication is reported explicitly; a
caller must inspect the destination before retrying. Unsupported filesystem
hard links fail rather than falling back to an overwrite-prone operation.

The trusted-parent model excludes a hostile process running as the same user
that can rename directories or rewrite open files. The implementation does not
claim protection from an administrator or compromised host. A crash may leave a
private staging directory, including plaintext during encrypted import/export.
Normal success and handled errors clean it up. Full-disk encryption and temporary
directory policy remain deployment responsibilities. File removal is not secure
erasure.

## Bounds and tested scope

The format supports a database up to 512 MiB and up to 100,000 records per checked
table. Existing snapshot bounds still apply. The default 30-second deadline is
configurable from 0.1 to 3,600 seconds. Database and archive I/O are streamed;
the existing snapshot verifier can buffer one snapshot's selected bytes. Allow
temporary disk capacity for the database copy, archive and optional encrypted
copy; encrypted import needs temporary plaintext while authenticating and checking.

The tests cover a complete workspace/store loss, two retained requirement
revisions, confirmed and uncertain actions, a concurrent writer during a paged
backup, encrypted roundtrip, wrong keys, corruption, invalid containers,
oversized directory metadata, symlinks, special files, insecure key permissions,
destination races and failed-copy cleanup. These are controlled local tests,
not physical-device failure, power-loss, off-host transport or key-escrow tests.

## Primary documentation consulted

- [Python 3.12 SQLite backup API](https://docs.python.org/3.12/library/sqlite3.html#sqlite3.Connection.backup)
- [SQLite Online Backup API](https://www.sqlite.org/backup.html)
- [Python 3.12 ZIP archives](https://docs.python.org/3.12/library/zipfile.html)
- [PKWARE ZIP format specification](https://pkware.cachefly.net/webdocs/casestudies/APPNOTE.TXT)
- [Cryptography GCM mode and finalization](https://cryptography.io/en/stable/hazmat/primitives/symmetric-encryption/)
- [Cryptography authenticated encryption](https://cryptography.io/en/stable/hazmat/primitives/aead/)

Checked 30 November 2026. Encryption was exercised with cryptography 50.0.0 in
this environment; deployment dependency and operating-system support must be
maintained separately.
