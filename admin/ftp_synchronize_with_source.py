#!/usr/bin/env python3
"""
Synchronize local data with the ISPRA FTP source (repository admin use only).
"""

import ftplib
import json
import logging
import argparse
import os
import posixpath
from pathlib import Path
from typing import List, Optional, Tuple
from ftp_config import FTP_HOST, FTP_REMOTE_DIR, LOCAL_DIR, CHUNK_SIZE, FORCE_OVERWRITE

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

TEXT_EXTENSIONS = {'.csv', '.txt'}

# Top-level folders under the local data dir that are not mirrored from the
# FTP: never deleted by the sync and not shown in the final file tree.
EXCLUDED_LOCAL_DIRS = {'processed'}

# Records the remote size and modification time of each downloaded file, so
# unchanged files are skipped on the next run. Hidden, so the stale-file
# cleanup and the file tree ignore it.
MANIFEST_NAME = '.ftp_manifest.json'


def normalize_to_utf8(local_file: Path) -> None:
    """Re-encode a downloaded text file to UTF-8 in place, if it isn't already.

    ISPRA's source files are not consistently encoded (a mix of UTF-8,
    Windows-1252 and Latin-1), so binary FTP transfer alone does not
    guarantee UTF-8 output. Falls back to Windows-1252, a superset of
    Latin-1 covering the Western-European characters seen in this dataset,
    which decodes any byte sequence without raising.
    """
    suffix = Path(local_file.name.removesuffix('.part')).suffix.lower()
    if suffix not in TEXT_EXTENSIONS:
        return

    raw = local_file.read_bytes()

    try:
        raw.decode('utf-8')
        return
    except UnicodeDecodeError:
        pass

    text = raw.decode('cp1252')
    local_file.write_text(text, encoding='utf-8')
    logger.info(f"Converted to UTF-8: {local_file}")


class FTPDownloader:
    def __init__(self, host: str, username: str, password: str, remote_dir: str, local_dir: str):
        self.host = host
        self.username = username
        self.password = password
        self.remote_dir = remote_dir
        self.local_dir = Path(local_dir)
        self.ftp = None
        self.downloaded_files = []
        self.remote_files = {}  # relative path -> (size, modify or None)
        self.remote_dirs = set()
        self.scan_complete = True
        self.use_mlsd = True
        self.manifest_path = self.local_dir / MANIFEST_NAME
        self.manifest = self._load_manifest()

    def _load_manifest(self) -> dict:
        try:
            return json.loads(self.manifest_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            logger.warning(f"Ignoring unreadable manifest {self.manifest_path}: {e}")
            return {}

    def _save_manifest(self) -> None:
        tmp = self.manifest_path.with_name(MANIFEST_NAME + '.tmp')
        tmp.write_text(json.dumps(self.manifest, indent=1, sort_keys=True), encoding='utf-8')
        os.replace(tmp, self.manifest_path)

    def connect(self) -> bool:
        """Connect to FTP server."""
        try:
            logger.info(f"Connecting to FTP server: {self.host}")
            self.ftp = ftplib.FTP(self.host)
            self.ftp.login(self.username, self.password)
            self.ftp.cwd(self.remote_dir)
            logger.info(f"Connected to FTP server {self.host}, remote directory: {self.remote_dir}")
            return True
        except Exception as e:
            logger.error(f"Failed to connect to FTP server: {e}")
            return False

    def disconnect(self):
        """Disconnect from FTP server."""
        if self.ftp:
            try:
                self.ftp.quit()
                logger.info("Disconnected from FTP server")
            except Exception:
                pass

    def _remote_abs(self, rel_dir: str) -> str:
        """Absolute remote path for a directory given relative to remote_dir."""
        return posixpath.join(self.remote_dir, rel_dir) if rel_dir else self.remote_dir

    def list_directory(self, rel_dir: str = "") -> List[Tuple[str, int, str, Optional[str]]]:
        """List the entries of a remote directory (relative to remote_dir).

        Returns (name, size, type, modify) tuples, where type is 'd' for
        directories and modify is the MLSD UTC timestamp (YYYYMMDDHHMMSS), or
        None when the server only supports LIST.
        Raises on FTP errors so callers can tell a failed listing from an empty one.
        """
        self.ftp.cwd(self._remote_abs(rel_dir))

        if self.use_mlsd:
            try:
                entries = self._list_mlsd()
                logger.info(f"Found {len(entries)} items in {rel_dir or 'root'}")
                return entries
            except ftplib.error_perm as e:
                logger.warning(f"MLSD not supported ({e}); falling back to LIST, "
                               "all files will be downloaded")
                self.use_mlsd = False

        return self._list_plain(rel_dir)

    def _list_mlsd(self) -> List[Tuple[str, int, str, Optional[str]]]:
        """List the current directory with MLSD (exact size and modification time)."""
        entries = []
        for name, facts in self.ftp.mlsd(facts=['type', 'size', 'modify']):
            logger.debug(f"  MLSD {name}: {facts}")
            fact_type = facts.get('type', '').lower()
            if fact_type in ('cdir', 'pdir') or name in ('.', '..'):
                continue
            item_type = 'd' if fact_type == 'dir' else '-'
            try:
                size = int(facts.get('size', 0))
            except ValueError:
                size = 0
            entries.append((name, size, item_type, facts.get('modify')))
        return entries

    def _list_plain(self, rel_dir: str) -> List[Tuple[str, int, str, Optional[str]]]:
        """List the current directory with LIST (or NLST); no modification times."""
        lines = []
        self.ftp.retrlines('LIST', lines.append)
        logger.debug(f"Raw FTP LIST output for {rel_dir or 'root'}:")
        for line in lines:
            logger.debug(f"  {line}")

        entries = []
        for line in lines:
            parts = line.split(maxsplit=8)
            if len(parts) < 9:
                logger.debug(f"Skipping line with insufficient parts: {line}")
                continue
            name = parts[8]
            if name in ('.', '..'):
                continue
            try:
                size = int(parts[4])
            except ValueError:
                size = 0
            entries.append((name, size, parts[0][0], None))

        if not entries:
            # Some servers return an unparsable LIST; fall back to NLST and
            # probe each name with CWD to tell directories from files.
            names = []
            try:
                self.ftp.retrlines('NLST', names.append)
            except ftplib.error_perm as e:
                logger.debug(f"NLST failed for {rel_dir or 'root'}: {e}")
            for name in names:
                name = posixpath.basename(name)
                if name in ('.', '..'):
                    continue
                try:
                    self.ftp.cwd(posixpath.join(self._remote_abs(rel_dir), name))
                    entries.append((name, 0, 'd', None))
                except ftplib.error_perm:
                    entries.append((name, 0, '-', None))
            self.ftp.cwd(self._remote_abs(rel_dir))

        logger.info(f"Found {len(entries)} items in {rel_dir or 'root'}")
        return entries

    def scan_remote(self, rel_dir: str = "") -> None:
        """Recursively collect remote files and directories into
        self.remote_files ({relative path: (size, modify)}) and self.remote_dirs.
        Any listing failure clears self.scan_complete."""
        try:
            entries = self.list_directory(rel_dir)
        except Exception as e:
            logger.error(f"Failed to list directory {rel_dir or 'root'}: {e}")
            self.scan_complete = False
            return

        for name, size, item_type, modify in entries:
            rel_path = posixpath.join(rel_dir, name) if rel_dir else name
            if item_type == 'd':
                self.remote_dirs.add(rel_path)
                self.scan_remote(rel_path)
            else:
                self.remote_files[rel_path] = (size, modify)

    def needs_download(self, rel_path: str) -> bool:
        """True unless the local copy matches the size and modification time
        recorded in the manifest when it was last downloaded."""
        size, modify = self.remote_files[rel_path]
        if FORCE_OVERWRITE or modify is None:
            return True
        if not (self.local_dir / rel_path).is_file():
            return True
        return self.manifest.get(rel_path) != {'size': size, 'modify': modify}

    def download_file(self, rel_path: str) -> bool:
        """Download a single remote file (path relative to remote_dir).

        Writes to a .part file first, so a failed transfer leaves the previous
        local copy intact, then records the remote size/modify in the manifest.
        """
        size, modify = self.remote_files[rel_path]
        local_file = self.local_dir / rel_path
        part_file = local_file.with_name(local_file.name + '.part')
        try:
            local_file.parent.mkdir(parents=True, exist_ok=True)
            logger.info(f"Downloading: {rel_path} ({size:,} bytes)")

            remote_file = posixpath.join(self.remote_dir, rel_path)
            with open(part_file, 'wb') as f:
                self.ftp.retrbinary(f'RETR {remote_file}', f.write, blocksize=CHUNK_SIZE)

            if size > 0 and part_file.stat().st_size != size:
                logger.warning(
                    f"Size mismatch for {rel_path}: expected {size}, got {part_file.stat().st_size}"
                )
                part_file.unlink()
                return False

            normalize_to_utf8(part_file)
            os.replace(part_file, local_file)

            if modify is not None:
                self.manifest[rel_path] = {'size': size, 'modify': modify}
            else:
                self.manifest.pop(rel_path, None)
            self._save_manifest()

            self.downloaded_files.append(local_file)
            logger.info(f"Downloaded: {rel_path} -> {local_file}")
            return True

        except Exception as e:
            logger.error(f"Failed to download {rel_path}: {e}")
            try:
                part_file.unlink()
            except OSError:
                pass
            return False

    def find_stale_local(self) -> Tuple[List[Path], List[Path]]:
        """Local files and directories that no longer exist on the FTP.

        Top-level folders in EXCLUDED_LOCAL_DIRS (e.g. 'processed') and
        hidden entries are never considered.
        """
        stale_files, stale_dirs = [], []
        for root, dirs, files in os.walk(self.local_dir, topdown=True):
            root_path = Path(root)
            rel_root = root_path.relative_to(self.local_dir).as_posix()
            if rel_root == '.':
                rel_root = ''
                dirs[:] = [d for d in dirs if d not in EXCLUDED_LOCAL_DIRS]
            dirs[:] = [d for d in dirs if not d.startswith('.')]

            for name in files:
                if name.startswith('.'):
                    continue
                rel = posixpath.join(rel_root, name) if rel_root else name
                if rel not in self.remote_files:
                    stale_files.append(root_path / name)
            for name in dirs:
                rel = posixpath.join(rel_root, name) if rel_root else name
                if rel not in self.remote_dirs:
                    stale_dirs.append(root_path / name)
        return stale_files, stale_dirs

    def remove_stale_local(self) -> int:
        """Delete local files/directories that are no longer on the FTP."""
        stale_files, stale_dirs = self.find_stale_local()
        for path in stale_files:
            try:
                path.unlink()
                logger.info(f"Removed (no longer on FTP): {path.relative_to(self.local_dir)}")
            except OSError as e:
                logger.error(f"Failed to remove {path}: {e}")
        # Deepest first, so nested stale directories empty out before their parents
        for path in sorted(stale_dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                path.rmdir()
                logger.info(f"Removed directory (no longer on FTP): {path.relative_to(self.local_dir)}/")
            except OSError as e:
                logger.warning(f"Could not remove directory {path}: {e}")
        return len(stale_files)

    def download_all_files(self) -> bool:
        """Download all remote files, then remove local files no longer on the FTP."""
        if not self.connect():
            return False

        try:
            logger.info("Scanning remote directory...")
            self.scan_remote()
            if not self.remote_files:
                logger.error("No files found on the FTP; nothing synchronized")
                return False

            to_download = [rel for rel in sorted(self.remote_files) if self.needs_download(rel)]
            unchanged = len(self.remote_files) - len(to_download)
            for rel in sorted(set(self.remote_files) - set(to_download)):
                logger.info(f"Unchanged, skipping: {rel}")
            logger.info(f"Starting download of {len(to_download)} of {len(self.remote_files)} files...")
            failed = [rel for rel in to_download if not self.download_file(rel)]

            if self.scan_complete:
                removed = self.remove_stale_local()
                for rel in set(self.manifest) - set(self.remote_files):
                    del self.manifest[rel]
                self._save_manifest()
            else:
                removed = 0
                logger.warning("Remote listing was incomplete: skipping removal of local files")

            logger.info("Download summary:")
            logger.info(f"  Downloaded: {len(to_download) - len(failed)} files")
            logger.info(f"  Unchanged: {unchanged} files")
            logger.info(f"  Failed: {len(failed)} files")
            logger.info(f"  Removed locally: {removed} files")
            for rel in failed:
                logger.error(f"  Failed: {rel}")

            return self.scan_complete and not failed
        finally:
            self.disconnect()

    def dry_run(self) -> None:
        """List remote files and the local files a sync would remove."""
        if not self.connect():
            return
        try:
            self.scan_remote()
        finally:
            self.disconnect()

        logger.info("Remote files:")
        for rel, (size, modify) in sorted(self.remote_files.items()):
            status = "would download" if self.needs_download(rel) else "unchanged"
            logger.info(f"  📄 {rel} ({size:,} bytes, modified {modify or 'unknown'}) - {status}")

        if not self.scan_complete or not self.remote_files:
            logger.warning("Remote listing was incomplete: a sync would not remove local files")
            return
        stale_files, stale_dirs = self.find_stale_local()
        if not stale_files and not stale_dirs:
            logger.info("No local files would be removed")
        for path in stale_files:
            logger.info(f"  Would remove: {path.relative_to(self.local_dir)}")
        for path in stale_dirs:
            logger.info(f"  Would remove directory: {path.relative_to(self.local_dir)}/")

    def print_file_tree(self):
        """Print a tree view of the data subfolders, excluding EXCLUDED_LOCAL_DIRS."""
        logger.info("File structure:")
        subdirs = sorted(
            p for p in self.local_dir.iterdir()
            if p.is_dir() and p.name not in EXCLUDED_LOCAL_DIRS and not p.name.startswith('.')
        )
        for subdir in subdirs:
            logger.info(f"📁 {subdir.name}/")
            self._print_tree(subdir, prefix="")

    def _print_tree(self, directory: Path, prefix: str):
        """Recursively print the contents of a directory as a tree."""
        items = sorted(directory.iterdir())
        for i, item in enumerate(items):
            is_last = i == len(items) - 1
            branch = "└── " if is_last else "├── "
            if item.is_dir():
                logger.info(f"{prefix}{branch}📁 {item.name}/")
                self._print_tree(item, prefix + ("    " if is_last else "│   "))
            else:
                logger.info(f"{prefix}{branch}📄 {item.name} ({item.stat().st_size:,} bytes)")


def main():
    """Synchronize local data with the ISPRA FTP source."""
    parser = argparse.ArgumentParser(
        description="Synchronize local data with the ISPRA FTP source (repository admin use only)"
    )
    parser.add_argument("--dry-run", action="store_true", help="List files without downloading")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose logging")
    parser.add_argument("--force", action="store_true",
                        help="Download all files, even those unchanged since the last sync")
    parser.add_argument("--username", required=True, help="FTP username")
    parser.add_argument("--password", required=True, help="FTP password")

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    global FORCE_OVERWRITE
    if args.force:
        FORCE_OVERWRITE = True
        logger.info("Force overwrite enabled via command line")

    local_path = Path(LOCAL_DIR)
    local_path.mkdir(parents=True, exist_ok=True)

    logger.info(f"Starting synchronization to {LOCAL_DIR}")
    logger.info(f"FTP Server: {FTP_HOST}")
    logger.info(f"Remote Directory: {FTP_REMOTE_DIR}")
    logger.info(f"Force Overwrite: {FORCE_OVERWRITE}")

    downloader = FTPDownloader(
        host=FTP_HOST,
        username=args.username,
        password=args.password,
        remote_dir=FTP_REMOTE_DIR,
        local_dir=LOCAL_DIR
    )

    if args.dry_run:
        downloader.dry_run()
        return 0

    success = downloader.download_all_files()

    if success:
        logger.info("Synchronization completed successfully!")
        downloader.print_file_tree()
        return 0

    logger.error("Synchronization failed!")
    return 1


if __name__ == "__main__":
    exit(main())
