#!/usr/bin/env python
# Licensed to Cloudera, Inc. under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  Cloudera, Inc. licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import re
import sys
import time
import shutil
import logging
import tempfile
import threading
from collections import defaultdict

from desktop.conf import TEMP_CLEANUP
from desktop.lib.temp_paths import (
  ARCHIVE_TEMP_PREFIX,
  ARCHIVE_UPLOAD_TEMPDIR_KEY,
  INDEXER_CONFIG_DIR_PREFIX,
  INDEXER_STAGING_PREFIX,
  LEGACY_TMP_PREFIX,
  MAKO_DIR_PREFIX,
  TEMP_CLEANUP_LOCK_NAME,
  VAULT_DIR_PREFIX,
  is_system_tempdir,
  validate_archive_tempdir,
)
from desktop.lib.upload_lifecycle import (
  UPLOAD_MARKER_DIR_NAME,
  UploadLifecycleError,
  cleanup_stale_markers,
  is_marker_active,
  is_safe_upload_id,
  marker_path,
  read_marker,
  remove_marker,
)

try:
  import fcntl
except ImportError:
  fcntl = None

LOG = logging.getLogger(__name__)

LOCK_FILE_NAME = TEMP_CLEANUP_LOCK_NAME
ARCHIVE_STATUS_CLEANED = 'cleaned'
ARCHIVE_STATUS_SKIPPED = 'skipped'
ARCHIVE_STATUS_DISABLED = 'disabled'
TEMP_CLEANUP_LOCK_MODE = 0o600
SERVER_COMMANDS = ('runserver', 'rungunicornserver', 'runcpserver')
DJANGO_UPLOAD_PATTERN = re.compile(r'^tmp.*\.upload(?:\..+)?\Z')
INDEXER_STAGING_PATTERN = re.compile(
  r'^(?:%s)?[^/]+_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[^/]*;.*\.csv\Z'
  % re.escape(INDEXER_STAGING_PREFIX),
  re.IGNORECASE,
)
ARCHIVE_PART_PATTERN = re.compile(r'^(?P<upload_id>[A-Za-z0-9-]+)_(?P<part_index>\d+)\Z')
MALFORMED_CHUNK_PATTERN = re.compile(r'^_(?P<part_index>\d+)\Z')

_service = None
_service_guard = threading.Lock()


def _cutoff(ttl_hours):
  return time.time() - ttl_hours * 3600


def _is_old(path, cutoff):
  try:
    return os.lstat(path).st_mtime < cutoff
  except OSError:
    return False


def _pid_from_name(name, prefix):
  match = re.match(r'^%s(\d+)_' % re.escape(prefix), name)
  return int(match.group(1)) if match else None


def _is_zombie(pid):
  try:
    with open('/proc/%s/stat' % pid) as stat_file:
      stat = stat_file.read()
    return stat.rsplit(')', 1)[1].strip().split()[0] == 'Z'
  except (OSError, IndexError):
    return False


def _is_process_alive(pid):
  if _is_zombie(pid):
    return False
  try:
    os.kill(pid, 0)
  except ProcessLookupError:
    return False
  except PermissionError:
    return True
  except OSError:
    return False
  return True


def _remove_dir(path, root, dry_run):
  try:
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(path)
    if real_path == real_root or os.path.commonpath([real_root, real_path]) != real_root:
      LOG.warning('Refusing to remove a path outside of %s: %s', root, path)
      return False
  except (OSError, ValueError):
    LOG.warning('Refusing to remove a path that cannot be validated: %s', path)
    return False

  if dry_run:
    LOG.info('[dry-run] Would remove directory %s', path)
    return True

  try:
    shutil.rmtree(path)
    LOG.info('Removed directory %s', path)
    return True
  except OSError as error:
    LOG.warning('Failed to remove directory %s: %s', path, error)
    return False


def _remove_file(path, dry_run):
  if dry_run:
    LOG.info('[dry-run] Would remove file %s', path)
    return True
  try:
    os.unlink(path)
    LOG.info('Removed file %s', path)
    return True
  except FileNotFoundError:
    return True
  except OSError as error:
    LOG.warning('Failed to remove file %s: %s', path, error)
    return False


def _is_empty_dir(path):
  try:
    with os.scandir(path) as entries:
      return next(entries, None) is None
  except OSError:
    return False


def _is_mako_module_dir(path):
  found_mako = False
  for current, dirs, files in os.walk(path):
    dirs[:] = [directory for directory in dirs if not os.path.islink(os.path.join(current, directory))]
    for name in files:
      if name.endswith('.mako.py'):
        found_mako = True
      elif not name.endswith(('.py', '.pyc', '.pyo')):
        return False
  return found_mako


def _cleanup_prefixed_dirs(root, prefix, ttl_hours, dry_run, clean_legacy):
  cutoff = _cutoff(ttl_hours)
  removed = []
  try:
    entries = os.scandir(root)
  except OSError as error:
    LOG.warning('Cannot scan %s: %s', root, error)
    return removed

  with entries:
    for entry in entries:
      try:
        if not entry.is_dir(follow_symlinks=False) or not entry.name.startswith(prefix):
          continue
      except OSError:
        continue

      pid = _pid_from_name(entry.name, prefix)
      if pid is not None and _is_process_alive(pid):
        continue
      if pid is None and not clean_legacy:
        continue
      if not _is_old(entry.path, cutoff):
        continue
      if _remove_dir(entry.path, root, dry_run):
        removed.append(entry.path)

  return removed


def cleanup_mako_dirs(root=None, ttl_hours=None, dry_run=False, clean_legacy=False, clean_legacy_empty=False):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  removed = _cleanup_prefixed_dirs(root, MAKO_DIR_PREFIX, ttl_hours, dry_run, clean_legacy)

  if clean_legacy or clean_legacy_empty:
    cutoff = _cutoff(ttl_hours)
    try:
      entries = os.scandir(root)
    except OSError as error:
      LOG.warning('Cannot scan %s: %s', root, error)
      return removed

    with entries:
      for entry in entries:
        try:
          if (
            not entry.is_dir(follow_symlinks=False)
            or not entry.name.startswith(LEGACY_TMP_PREFIX)
            or not _is_old(entry.path, cutoff)
          ):
            continue
          if clean_legacy and _is_mako_module_dir(entry.path):
            should_remove = True
          elif clean_legacy_empty and _is_empty_dir(entry.path):
            should_remove = True
          else:
            should_remove = False
        except OSError:
          continue
        if should_remove and _remove_dir(entry.path, root, dry_run):
          removed.append(entry.path)

  return removed


def cleanup_vault_dirs(root=None, ttl_hours=None, dry_run=False, clean_legacy=False, clean_legacy_vault=True):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  return _cleanup_prefixed_dirs(root, VAULT_DIR_PREFIX, ttl_hours, dry_run, clean_legacy or clean_legacy_vault)


def _is_system_tempdir(directory):
  return is_system_tempdir(directory)


def _archive_temp_upload_id(name):
  if not name.startswith(ARCHIVE_TEMP_PREFIX):
    return None
  upload_id = name[len(ARCHIVE_TEMP_PREFIX):].split('_', 1)[0]
  return upload_id if is_safe_upload_id(upload_id) else None


def _has_active_marker(directory, upload_id, lease_seconds):
  try:
    return is_marker_active(
      read_marker(directory, upload_id),
      lease_seconds,
      path=marker_path(directory, upload_id),
    )
  except (OSError, UploadLifecycleError):
    # An unreadable marker directory must not make the cleaner delete an upload.
    return True


def cleanup_archive_tempdir(
  directory,
  ttl_hours=None,
  dry_run=False,
  clean_legacy=False,
  clean_malformed_chunks=False,
  active_lease_seconds=None,
):
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  active_lease_seconds = (
    TEMP_CLEANUP.ACTIVE_UPLOAD_LEASE_SECONDS.get()
    if active_lease_seconds is None else active_lease_seconds
  )
  cutoff = _cutoff(ttl_hours)
  removed = []

  if not directory or not os.path.isdir(directory):
    return removed

  if _is_system_tempdir(directory):
    LOG.warning('Refusing to clean the system temporary directory as an archive tempdir: %s', directory)
    return removed

  try:
    entries = list(os.scandir(directory))
  except OSError as error:
    LOG.warning('Cannot scan %s: %s', directory, error)
    return removed

  chunk_groups = defaultdict(list)
  for entry in entries:
    try:
      if entry.name == UPLOAD_MARKER_DIR_NAME:
        continue
      if entry.is_dir(follow_symlinks=False):
        if (entry.name.startswith(ARCHIVE_TEMP_PREFIX) or clean_legacy) and _is_old(entry.path, cutoff):
          if _remove_dir(entry.path, directory, dry_run):
            removed.append(entry.path)
        continue
      if not (entry.is_file(follow_symlinks=False) or entry.is_symlink()):
        continue
    except OSError:
      continue

    match = ARCHIVE_PART_PATTERN.match(entry.name)
    if match and is_safe_upload_id(match.group('upload_id')):
      chunk_groups[match.group('upload_id')].append(entry)
    elif clean_malformed_chunks and MALFORMED_CHUNK_PATTERN.match(entry.name):
      if _is_old(entry.path, cutoff) and _remove_file(entry.path, dry_run):
        action = 'Would remove' if dry_run else 'Removed'
        LOG.info('%s malformed chunk file %s (reason=malformed_orphan)', action, entry.path)
        removed.append(entry.path)
    elif entry.name.startswith(ARCHIVE_TEMP_PREFIX):
      upload_id = _archive_temp_upload_id(entry.name)
      if upload_id and _has_active_marker(directory, upload_id, active_lease_seconds):
        LOG.info('Preserving in-flight upload %s (reason=active_marker)', upload_id)
        continue
      if _is_old(entry.path, cutoff) and _remove_file(entry.path, dry_run):
        removed.append(entry.path)

  for upload_id, parts in chunk_groups.items():
    try:
      if _has_active_marker(directory, upload_id, active_lease_seconds):
        LOG.info('Preserving upload %s (reason=active_marker)', upload_id)
        continue
      latest_mtime = max(os.lstat(entry.path).st_mtime for entry in parts)
    except OSError:
      continue
    if latest_mtime >= cutoff:
      continue
    removed_count = 0
    for entry in parts:
      if _remove_file(entry.path, dry_run):
        removed.append(entry.path)
        removed_count += 1
    if removed_count == len(parts) and not dry_run:
      try:
        remove_marker(directory, upload_id)
      except (OSError, UploadLifecycleError) as error:
        LOG.warning('Cannot remove upload marker for %s: %s', upload_id, error)

  return removed


def _cleanup_matching_files(root, matcher, ttl_hours, dry_run):
  cutoff = _cutoff(ttl_hours)
  removed = []
  try:
    entries = os.scandir(root)
  except OSError as error:
    LOG.warning('Cannot scan %s: %s', root, error)
    return removed

  with entries:
    for entry in entries:
      try:
        if not entry.is_file(follow_symlinks=False):
          continue
        if not matcher(entry.name) or not _is_old(entry.path, cutoff):
          continue
      except OSError:
        continue
      if _remove_file(entry.path, dry_run):
        removed.append(entry.path)

  return removed


def cleanup_django_uploads(root=None, ttl_hours=None, dry_run=False):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  return _cleanup_matching_files(root, DJANGO_UPLOAD_PATTERN.match, ttl_hours, dry_run)


def cleanup_indexer_staging(root=None, ttl_hours=None, dry_run=False):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  return _cleanup_matching_files(root, INDEXER_STAGING_PATTERN.match, ttl_hours, dry_run)


def cleanup_indexer_config_dirs(root=None, ttl_hours=None, dry_run=False):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  cutoff = _cutoff(ttl_hours)
  removed = []
  try:
    entries = os.scandir(root)
  except OSError as error:
    LOG.warning('Cannot scan %s: %s', root, error)
    return removed

  with entries:
    for entry in entries:
      try:
        if (
          not entry.is_dir(follow_symlinks=False)
          or not entry.name.startswith(INDEXER_CONFIG_DIR_PREFIX)
          or not _is_old(entry.path, cutoff)
        ):
          continue
      except OSError:
        continue
      if _remove_dir(entry.path, root, dry_run):
        removed.append(entry.path)

  return removed


def _is_legacy_indexer_config_dir(path):
  for relative_path in (
    os.path.join('solr_configs', 'conf', 'solrconfig.xml'),
    os.path.join('solr_configs', 'conf', 'schema.xml'),
  ):
    if os.path.isfile(os.path.join(path, relative_path)):
      return True
  return False


def cleanup_legacy_indexer_config_dirs(root=None, ttl_hours=None, dry_run=False):
  root = root or tempfile.gettempdir()
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  cutoff = _cutoff(ttl_hours)
  removed = []
  try:
    entries = os.scandir(root)
  except OSError as error:
    LOG.warning('Cannot scan %s: %s', root, error)
    return removed

  with entries:
    for entry in entries:
      try:
        if (
          not entry.is_dir(follow_symlinks=False)
          or not entry.name.startswith(LEGACY_TMP_PREFIX)
          or not _is_old(entry.path, cutoff)
          or not _is_legacy_indexer_config_dir(entry.path)
        ):
          continue
      except OSError:
        continue
      if _remove_dir(entry.path, root, dry_run):
        removed.append(entry.path)

  return removed


def _get_archive_tempdir():
  try:
    from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR
    return ARCHIVE_UPLOAD_TEMPDIR.get()
  except Exception as error:
    LOG.debug('Cannot read the filebrowser archive temp directory: %s', error)
    return None


def log_archive_tempdir_configuration(create=False):
  configured = _get_archive_tempdir()
  validation = validate_archive_tempdir(configured, create=create)
  LOG.info(
    'Archive upload tempdir: configured=%r resolved=%s TMPDIR=%s',
    configured,
    validation.path or '<unset>',
    tempfile.gettempdir(),
  )
  if not validation.valid:
    missing_only = all('does not exist' in error for error in validation.errors)
    if missing_only:
      LOG.warning('Archive upload tempdir will be created on first upload: %s', validation.path)
    else:
      LOG.error(
        'Invalid filebrowser.archive_upload_tempdir %r: %s',
        configured,
        '; '.join(validation.errors),
      )
  return validation


def run_cleanup(
  ttl_hours=None,
  dry_run=None,
  clean_legacy=None,
  clean_legacy_empty=None,
  clean_legacy_vault=None,
  clean_legacy_indexer_config=None,
  clean_legacy_archive=None,
  clean_malformed_chunk_files=None,
):
  ttl_hours = TEMP_CLEANUP.TTL_HOURS.get() if ttl_hours is None else ttl_hours
  dry_run = TEMP_CLEANUP.DRY_RUN.get() if dry_run is None else dry_run
  clean_legacy = TEMP_CLEANUP.CLEAN_LEGACY_MAKO_DIRS.get() if clean_legacy is None else clean_legacy
  clean_legacy_empty = (
    TEMP_CLEANUP.CLEAN_LEGACY_EMPTY_MAKO_DIRS.get() if clean_legacy_empty is None else clean_legacy_empty
  )
  clean_legacy_vault = TEMP_CLEANUP.CLEAN_LEGACY_VAULT_DIRS.get() if clean_legacy_vault is None else clean_legacy_vault
  clean_legacy_indexer_config = (
    TEMP_CLEANUP.CLEAN_LEGACY_INDEXER_CONFIG_TEMPS.get()
    if clean_legacy_indexer_config is None else clean_legacy_indexer_config
  )
  clean_legacy_archive = (
    TEMP_CLEANUP.CLEAN_LEGACY_ARCHIVE_DIRS.get() if clean_legacy_archive is None else clean_legacy_archive
  )
  clean_malformed_chunk_files = (
    TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.get()
    if clean_malformed_chunk_files is None else clean_malformed_chunk_files
  )

  active_lease_seconds = TEMP_CLEANUP.ACTIVE_UPLOAD_LEASE_SECONDS.get()
  archive_enabled = TEMP_CLEANUP.CLEAN_ARCHIVE_TEMPDIR.get()
  archive_validation = validate_archive_tempdir(_get_archive_tempdir()) if archive_enabled else None
  archive_errors = []
  upload_marker_items = []
  if archive_enabled and archive_validation.valid:
    if _is_system_tempdir(archive_validation.path):
      archive_errors = [
        '%s must not be the system temporary directory: %s'
        % (ARCHIVE_UPLOAD_TEMPDIR_KEY, archive_validation.path)
      ]
      LOG.warning('Skipping archive tempdir cleanup: %s', '; '.join(archive_errors))
      archive_items = []
      archive_status = ARCHIVE_STATUS_SKIPPED
    else:
      archive_items = cleanup_archive_tempdir(
        archive_validation.path,
        ttl_hours=ttl_hours,
        dry_run=dry_run,
        clean_legacy=clean_legacy_archive,
        clean_malformed_chunks=clean_malformed_chunk_files,
        active_lease_seconds=active_lease_seconds,
      )
      upload_marker_items = cleanup_stale_markers(
        archive_validation.path,
        active_lease_seconds,
        dry_run=dry_run,
      )
      archive_status = ARCHIVE_STATUS_CLEANED
  elif archive_enabled:
    archive_errors = list(archive_validation.errors)
    LOG.warning('Skipping archive tempdir cleanup: %s', '; '.join(archive_errors))
    archive_items = []
    archive_status = ARCHIVE_STATUS_SKIPPED
  else:
    archive_items = []
    archive_status = ARCHIVE_STATUS_DISABLED

  result = {
    'mako': cleanup_mako_dirs(
      ttl_hours=ttl_hours,
      dry_run=dry_run,
      clean_legacy=clean_legacy,
      clean_legacy_empty=clean_legacy_empty,
    ),
    'vault': cleanup_vault_dirs(
      ttl_hours=ttl_hours,
      dry_run=dry_run,
      clean_legacy=clean_legacy,
      clean_legacy_vault=clean_legacy_vault,
    ),
    'archive': archive_items,
    'upload_markers': upload_marker_items,
    'django_uploads': (
      cleanup_django_uploads(ttl_hours=ttl_hours, dry_run=dry_run)
      if TEMP_CLEANUP.CLEAN_DJANGO_UPLOADS.get() else []
    ),
    'indexer_staging': (
      cleanup_indexer_staging(ttl_hours=ttl_hours, dry_run=dry_run)
      if TEMP_CLEANUP.CLEAN_INDEXER_STAGING.get() else []
    ),
    'indexer_config': (
      cleanup_indexer_config_dirs(ttl_hours=ttl_hours, dry_run=dry_run)
      if TEMP_CLEANUP.CLEAN_INDEXER_CONFIG_TEMPS.get() else []
    ),
    'legacy_indexer_config': (
      cleanup_legacy_indexer_config_dirs(ttl_hours=ttl_hours, dry_run=dry_run)
      if clean_legacy_indexer_config else []
    ),
    'archive_status': archive_status,
    'archive_tempdir': archive_validation.path if archive_validation else None,
    'archive_errors': archive_errors,
  }
  item_keys = (
    'mako', 'vault', 'archive', 'upload_markers', 'django_uploads',
    'indexer_staging', 'indexer_config', 'legacy_indexer_config',
  )
  LOG.info(
    'Hue temporary cleanup removed %d item(s): mako=%d vault=%d archive=%d upload_markers=%d '
    'django_uploads=%d indexer_staging=%d indexer_config=%d legacy_indexer_config=%d '
    '(ttl_hours=%s, dry_run=%s, archive_status=%s, archive_tempdir=%s)',
    sum(len(result[key]) for key in item_keys),
    len(result['mako']),
    len(result['vault']),
    len(result['archive']),
    len(result['upload_markers']),
    len(result['django_uploads']),
    len(result['indexer_staging']),
    len(result['indexer_config']),
    len(result['legacy_indexer_config']),
    ttl_hours,
    dry_run,
    result['archive_status'],
    result['archive_tempdir'],
  )
  return result


def _acquire_lock(lock_path):
  if fcntl is None:
    return -1
  try:
    file_descriptor = os.open(
      lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), TEMP_CLEANUP_LOCK_MODE
    )
  except OSError as error:
    LOG.warning('Cannot open Hue temporary cleanup lock %s: %s', lock_path, error)
    return None
  try:
    fcntl.flock(file_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError:
    os.close(file_descriptor)
    return None
  return file_descriptor


def _release_lock(file_descriptor):
  if fcntl is None or file_descriptor is None or file_descriptor < 0:
    return
  try:
    fcntl.flock(file_descriptor, fcntl.LOCK_UN)
  finally:
    os.close(file_descriptor)


def _lock_path(lock_path=None):
  return lock_path or os.path.join(tempfile.gettempdir(), LOCK_FILE_NAME)


def run_cleanup_locked(
  ttl_hours=None,
  dry_run=None,
  clean_legacy=None,
  clean_legacy_empty=None,
  clean_legacy_vault=None,
  clean_legacy_indexer_config=None,
  clean_legacy_archive=None,
  lock_path=None,
  clean_malformed_chunk_files=None,
):
  file_descriptor = _acquire_lock(_lock_path(lock_path))
  if file_descriptor is None:
    LOG.info('Hue temporary cleanup skipped: another cleanup is already running')
    return None
  try:
    return run_cleanup(
      ttl_hours=ttl_hours,
      dry_run=dry_run,
      clean_legacy=clean_legacy,
      clean_legacy_empty=clean_legacy_empty,
      clean_legacy_vault=clean_legacy_vault,
      clean_legacy_indexer_config=clean_legacy_indexer_config,
      clean_legacy_archive=clean_legacy_archive,
      clean_malformed_chunk_files=clean_malformed_chunk_files,
    )
  finally:
    _release_lock(file_descriptor)


def run_cleanup_loop(
  interval_seconds,
  ttl_hours=None,
  dry_run=None,
  clean_legacy=None,
  clean_legacy_empty=None,
  clean_legacy_vault=None,
  clean_legacy_indexer_config=None,
  clean_legacy_archive=None,
  lock_path=None,
  stop_event=None,
  clean_malformed_chunk_files=None,
):
  stop_event = stop_event or threading.Event()
  LOG.info('Hue temporary cleanup worker started (interval=%ss)', interval_seconds)

  while not stop_event.is_set():
    try:
      run_cleanup_locked(
        ttl_hours=ttl_hours,
        dry_run=dry_run,
        clean_legacy=clean_legacy,
        clean_legacy_empty=clean_legacy_empty,
        clean_legacy_vault=clean_legacy_vault,
        clean_legacy_indexer_config=clean_legacy_indexer_config,
        clean_legacy_archive=clean_legacy_archive,
        clean_malformed_chunk_files=clean_malformed_chunk_files,
        lock_path=lock_path,
      )
    except Exception as error:
      LOG.warning('Hue temporary cleanup failed: %s', error)
    if stop_event.wait(interval_seconds):
      break

  LOG.info('Hue temporary cleanup worker stopped')


class TempCleanupService(object):
  def __init__(
    self,
    interval_seconds,
    ttl_hours,
    dry_run,
    clean_legacy,
    clean_legacy_archive=False,
    lock_path=None,
    clean_malformed_chunk_files=None,
  ):
    self.interval_seconds = interval_seconds
    self.ttl_hours = ttl_hours
    self.dry_run = dry_run
    self.clean_legacy = clean_legacy
    self.clean_legacy_archive = clean_legacy_archive
    self.clean_malformed_chunk_files = clean_malformed_chunk_files
    self.lock_path = lock_path or os.path.join(tempfile.gettempdir(), LOCK_FILE_NAME)
    self._stop_event = threading.Event()
    self._thread = None

  def start(self):
    if self._thread is not None:
      return
    self._thread = threading.Thread(target=self._run, name='hue-temp-cleanup', daemon=True)
    self._thread.start()
    LOG.info(
      'Hue temporary cleanup started (interval=%ss, ttl=%sh, dry_run=%s)',
      self.interval_seconds,
      self.ttl_hours,
      self.dry_run,
    )

  def is_alive(self):
    return self._thread is not None and self._thread.is_alive()

  def stop(self):
    self._stop_event.set()

  def _run(self):
    while not self._stop_event.is_set():
      self._run_once()
      if self._stop_event.wait(self.interval_seconds):
        break

  def _run_once(self):
    try:
      run_cleanup_locked(
        ttl_hours=self.ttl_hours,
        dry_run=self.dry_run,
        clean_legacy=self.clean_legacy,
        clean_legacy_archive=self.clean_legacy_archive,
        clean_malformed_chunk_files=self.clean_malformed_chunk_files,
        lock_path=self.lock_path,
      )
    except Exception as error:
      LOG.warning('Hue temporary cleanup failed: %s', error)


def is_server_process(argv=None):
  argv = sys.argv if argv is None else argv
  if len(argv) < 2:
    return False
  return os.path.basename(argv[1]) in SERVER_COMMANDS


def start_temp_cleanup_service():
  global _service

  if not TEMP_CLEANUP.ENABLED.get() or not TEMP_CLEANUP.IN_PROCESS.get():
    return None

  with _service_guard:
    if _service is not None and _service.is_alive():
      return _service
    _service = TempCleanupService(
      interval_seconds=TEMP_CLEANUP.INTERVAL_SECONDS.get(),
      ttl_hours=TEMP_CLEANUP.TTL_HOURS.get(),
      dry_run=TEMP_CLEANUP.DRY_RUN.get(),
      clean_legacy=TEMP_CLEANUP.CLEAN_LEGACY_MAKO_DIRS.get(),
      clean_legacy_archive=TEMP_CLEANUP.CLEAN_LEGACY_ARCHIVE_DIRS.get(),
      clean_malformed_chunk_files=TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.get(),
    )
    _service.start()
    return _service


def start_if_server_process(argv=None):
  if not is_server_process(argv):
    return None
  return start_temp_cleanup_service()
