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
import json
import stat
import time
import errno
import socket
import tempfile

try:
  import fcntl
except ImportError:
  fcntl = None

UPLOAD_ID_PATTERN = re.compile(r'\A[A-Za-z0-9-]{1,64}\Z')

UPLOAD_MARKER_DIR_NAME = '.hue_upload_markers'
UPLOAD_MARKER_VERSION = 1
MARKER_DIR_MODE = 0o700
MARKER_FILE_MODE = 0o600
MARKER_SUFFIX = '.json'
LOCK_SUFFIX = '.lock'
MARKER_TEMP_SUFFIX = '.tmp'

STATE_ACTIVE = 'active'
STATE_COMPLETED = 'completed'
STATE_ABORTED = 'aborted'
MARKER_STATES = (STATE_ACTIVE, STATE_COMPLETED, STATE_ABORTED)
# An aborted upload may be retried by its owner. Only a completed upload is a hard tombstone.
TERMINAL_STATES = (STATE_COMPLETED,)


class UploadLifecycleError(Exception):
  pass


class UploadOwnershipError(UploadLifecycleError):
  pass


class UploadReplayError(UploadLifecycleError):
  pass


class UploadLockBusyError(UploadLifecycleError):
  pass


def is_safe_upload_id(upload_id):
  return isinstance(upload_id, str) and UPLOAD_ID_PATTERN.fullmatch(upload_id) is not None


def validate_upload_id(upload_id):
  if not is_safe_upload_id(upload_id):
    raise ValueError('Invalid upload id')
  return upload_id


def marker_dir(root, create=False):
  directory = os.path.join(os.path.abspath(root), UPLOAD_MARKER_DIR_NAME)
  if create:
    os.makedirs(directory, mode=MARKER_DIR_MODE, exist_ok=True)
  try:
    marker_stat = os.lstat(directory)
  except FileNotFoundError:
    return directory
  except OSError as error:
    raise UploadLifecycleError('Cannot inspect upload marker directory %s: %s' % (directory, error))

  if os.path.islink(directory) or not os.path.isdir(directory):
    raise UploadLifecycleError('Upload marker directory is not a directory: %s' % directory)
  if hasattr(os, 'getuid') and marker_stat.st_uid != os.getuid():
    raise UploadLifecycleError('Upload marker directory belongs to another user: %s' % directory)
  if stat.S_IMODE(marker_stat.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
    if not create:
      raise UploadLifecycleError('Upload marker directory must be private: %s' % directory)
    os.chmod(directory, MARKER_DIR_MODE)
  return directory


def marker_path(root, upload_id):
  return os.path.join(marker_dir(root), '%s%s' % (validate_upload_id(upload_id), MARKER_SUFFIX))


def lock_path(root, upload_id):
  return os.path.join(marker_dir(root), '%s%s' % (validate_upload_id(upload_id), LOCK_SUFFIX))


def _marker_mtime(path):
  try:
    return os.lstat(path).st_mtime
  except OSError:
    return None


def read_marker(root, upload_id):
  path = marker_path(root, upload_id)
  try:
    if os.path.islink(path) or not os.path.isfile(path):
      return None
    with open(path, encoding='utf-8') as marker_file:
      marker = json.load(marker_file)
  except (OSError, ValueError, TypeError):
    return None

  if not isinstance(marker, dict) or marker.get('upload_id') != upload_id:
    return None
  return marker


def _atomic_write_marker(path, payload):
  directory = os.path.dirname(path)
  os.makedirs(directory, mode=MARKER_DIR_MODE, exist_ok=True)
  if os.path.islink(directory) or not os.path.isdir(directory):
    raise UploadLifecycleError('Upload marker directory is not a directory: %s' % directory)
  file_descriptor, temporary_path = tempfile.mkstemp(
    prefix='.%s.' % os.path.basename(path),
    suffix=MARKER_TEMP_SUFFIX,
    dir=directory,
  )
  try:
    with os.fdopen(file_descriptor, 'w', encoding='utf-8') as marker_file:
      json.dump(payload, marker_file, sort_keys=True)
      marker_file.flush()
      os.fsync(marker_file.fileno())
    os.replace(temporary_path, path)
  except Exception:
    try:
      os.unlink(temporary_path)
    except OSError:
      pass
    raise


def write_marker(root, upload_id, expected_parts, expected_size, state, user, now=None):
  validate_upload_id(upload_id)
  if state not in MARKER_STATES:
    raise ValueError('Invalid upload marker state')
  if not user:
    raise UploadOwnershipError('Upload marker requires an owner: %s' % upload_id)

  marker_dir(root, create=True)
  now = time.time() if now is None else now
  existing = read_marker(root, upload_id)
  if existing is None and os.path.lexists(marker_path(root, upload_id)):
    raise UploadLifecycleError('Upload marker is unreadable: %s' % upload_id)
  if existing is not None:
    if existing.get('state') in TERMINAL_STATES:
      raise UploadReplayError('Upload id has already been used: %s' % upload_id)
    if existing.get('user') is not None and existing.get('user') != user:
      raise UploadOwnershipError('Upload id belongs to another user: %s' % upload_id)
    created_at = existing.get('created_at', now)
  else:
    created_at = now

  marker = {
    'version': UPLOAD_MARKER_VERSION,
    'upload_id': upload_id,
    'state': state,
    'created_at': created_at,
    'updated_at': now,
    'expected_parts': int(expected_parts),
    'expected_size': int(expected_size),
    'pid': os.getpid(),
    'host': socket.gethostname(),
    'user': user,
  }
  _atomic_write_marker(marker_path(root, upload_id), marker)
  return marker


def refresh_marker(root, upload_id, expected_parts, expected_size, user, state=STATE_ACTIVE, now=None):
  return write_marker(root, upload_id, expected_parts, expected_size, state, user, now=now)


def _mark_terminal(root, upload_id, user, state, locked):
  existing = read_marker(root, upload_id) or {}

  def write_transition():
    return write_marker(
      root,
      upload_id,
      existing.get('expected_parts', 0),
      existing.get('expected_size', 0),
      state,
      user,
    )

  if locked:
    return write_transition()
  with upload_lock(root, upload_id):
    return write_transition()


def mark_completed(root, upload_id, user, locked=False):
  if read_marker(root, upload_id) is None:
    return None
  return _mark_terminal(root, upload_id, user, STATE_COMPLETED, locked)


def mark_aborted(root, upload_id, user, locked=False):
  if read_marker(root, upload_id) is None:
    return None
  return _mark_terminal(root, upload_id, user, STATE_ABORTED, locked)


def remove_marker(root, upload_id):
  try:
    os.unlink(marker_path(root, upload_id))
  except FileNotFoundError:
    pass
  except OSError:
    pass


def is_marker_active(marker, lease_seconds, now=None, path=None):
  now = time.time() if now is None else now
  updated_at = marker.get('updated_at') if isinstance(marker, dict) else None
  if not isinstance(updated_at, (int, float)):
    updated_at = _marker_mtime(path)
  if updated_at is None:
    return False
  return now - updated_at <= lease_seconds


def iter_markers(root):
  directory = marker_dir(root)
  try:
    entries = os.scandir(directory)
  except OSError:
    return

  with entries:
    for entry in entries:
      try:
        if not entry.name.endswith(MARKER_SUFFIX) or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
          continue
      except OSError:
        continue
      upload_id = entry.name[:-len(MARKER_SUFFIX)]
      if not is_safe_upload_id(upload_id):
        continue
      yield upload_id, entry.path, read_marker(root, upload_id)


def cleanup_stale_markers(root, lease_seconds, dry_run=False, now=None):
  try:
    markers = list(iter_markers(root))
  except (OSError, UploadLifecycleError):
    return []

  removed = []
  for upload_id, path, marker in markers:
    if is_marker_active(marker, lease_seconds, now=now, path=path):
      continue
    if dry_run:
      removed.append(path)
      continue

    lock = upload_lock(root, upload_id, blocking=False)
    try:
      lock.acquire()
    except UploadLockBusyError:
      continue
    except (OSError, UploadLifecycleError):
      continue

    try:
      marker = read_marker(root, upload_id)
      if is_marker_active(marker, lease_seconds, now=now, path=path):
        continue
      remove_marker(root, upload_id)
      removed.append(path)
    finally:
      lock.release()
  return removed


def validate_upload_owner(root, upload_id, user):
  marker_dir(root, create=True)
  marker = read_marker(root, upload_id)
  if marker is None:
    if os.path.lexists(marker_path(root, upload_id)):
      raise UploadLifecycleError('Upload marker is unreadable: %s' % upload_id)
    return None
  if marker.get('state') in TERMINAL_STATES:
    raise UploadReplayError('Upload id has already been used: %s' % upload_id)
  if marker.get('state') not in MARKER_STATES:
    raise UploadLifecycleError('Invalid upload marker state for %s' % upload_id)
  if not marker.get('user') or marker.get('user') != user:
    raise UploadOwnershipError('Upload id belongs to another user: %s' % upload_id)
  return marker


class UploadLock(object):
  def __init__(self, root, upload_id, shared=False, blocking=True):
    self.root = root
    self.upload_id = validate_upload_id(upload_id)
    self.shared = shared
    self.blocking = blocking
    self.file_descriptor = None

  def acquire(self):
    if fcntl is None:
      return self

    marker_dir(self.root, create=True)
    self.file_descriptor = os.open(
      lock_path(self.root, self.upload_id),
      os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0),
      MARKER_FILE_MODE,
    )
    flags = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
    if not self.blocking:
      flags |= fcntl.LOCK_NB
    try:
      fcntl.flock(self.file_descriptor, flags)
    except OSError as error:
      os.close(self.file_descriptor)
      self.file_descriptor = None
      if error.errno in (errno.EAGAIN, errno.EACCES):
        raise UploadLockBusyError('Upload is busy: %s' % self.upload_id)
      raise
    return self

  def release(self):
    if self.file_descriptor is None:
      return
    if fcntl is not None:
      try:
        fcntl.flock(self.file_descriptor, fcntl.LOCK_UN)
      except OSError:
        pass
    os.close(self.file_descriptor)
    self.file_descriptor = None

  def __enter__(self):
    return self.acquire()

  def close(self):
    self.release()

  def __del__(self):
    try:
      self.release()
    except Exception:
      pass

  def __exit__(self, exc_type, exc_value, traceback):
    self.release()
    return False


def upload_lock(root, upload_id, shared=False, blocking=True):
  return UploadLock(root, upload_id, shared=shared, blocking=blocking)
