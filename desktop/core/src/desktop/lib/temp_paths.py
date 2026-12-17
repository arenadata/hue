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
import tempfile
from dataclasses import dataclass, field

ARCHIVE_UPLOAD_TEMPDIR_KEY = 'archive_upload_tempdir'
ARCHIVE_TEMPDIR_MODE = 0o700
ARCHIVE_TEMPDIR_ACCESS = os.R_OK | os.W_OK | os.X_OK
NUL_CHARACTER = '\x00'

MAKO_DIR_PREFIX = 'hue_mako_'
VAULT_DIR_PREFIX = 'hue_vault_'
INDEXER_STAGING_PREFIX = 'hue_indexer_'
INDEXER_CONFIG_DIR_PREFIX = 'hue_indexer_cfg_'
LEGACY_TMP_PREFIX = 'tmp'
TEMP_CLEANUP_LOCK_NAME = 'hue_temp_cleanup.lock'
ARCHIVE_TEMP_PREFIX = 'hue_archive_'
SMART_INDEXER_LIB_DIR_NAME = 'smart_indexer_lib'
HUE_CREATE_DB_DIR_NAME = 'hue_create_db'
HUE_UPLOADS_DIR_NAME = 'hue_uploads'

PROTECTED_TMP_NAMES = (
  SMART_INDEXER_LIB_DIR_NAME,
  HUE_CREATE_DB_DIR_NAME,
  HUE_UPLOADS_DIR_NAME,
  TEMP_CLEANUP_LOCK_NAME,
)

PROTECTED_TMP_PREFIXES = (
  MAKO_DIR_PREFIX,
  VAULT_DIR_PREFIX,
  INDEXER_STAGING_PREFIX,
  ARCHIVE_TEMP_PREFIX,
)


@dataclass
class ArchiveTempdirValidation:
  path: str = None
  exists: bool = False
  is_dir: bool = False
  is_writable: bool = False
  errors: list = field(default_factory=list)

  @property
  def valid(self):
    return not self.errors


def is_system_tempdir(directory):
  try:
    real_directory = os.path.realpath(directory)
    return real_directory in (os.path.realpath(tempfile.gettempdir()), os.path.realpath(os.path.sep))
  except OSError:
    return True


def resolve_archive_tempdir(value):
  if not isinstance(value, str) or not value.strip():
    raise ValueError('%s is not configured' % ARCHIVE_UPLOAD_TEMPDIR_KEY)
  if value != value.strip():
    raise ValueError('%s must not have leading or trailing whitespace' % ARCHIVE_UPLOAD_TEMPDIR_KEY)
  if NUL_CHARACTER in value:
    raise ValueError('%s contains an invalid NUL byte' % ARCHIVE_UPLOAD_TEMPDIR_KEY)
  if not os.path.isabs(value):
    raise ValueError('%s must be an absolute path: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, value))
  return os.path.realpath(value)


def validate_archive_tempdir(path, create=False):
  result = ArchiveTempdirValidation()
  try:
    result.path = resolve_archive_tempdir(path)
  except ValueError as error:
    result.errors.append(str(error))
    return result

  if create and not os.path.exists(result.path):
    try:
      os.makedirs(result.path, mode=ARCHIVE_TEMPDIR_MODE, exist_ok=True)
    except OSError as error:
      result.errors.append(
        'cannot create %s %s: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, result.path, error)
      )
      return result

  result.exists = os.path.exists(result.path)
  result.is_dir = os.path.isdir(result.path)

  if not result.exists:
    result.errors.append('%s does not exist: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, result.path))
  elif not result.is_dir:
    result.errors.append('%s is not a directory: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, result.path))
  else:
    result.is_writable = os.access(result.path, ARCHIVE_TEMPDIR_ACCESS)
    if not result.is_writable:
      result.errors.append('%s is not writable or accessible: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, result.path))
    if is_system_tempdir(result.path):
      result.errors.append(
        '%s must not be the system temporary directory: %s' % (ARCHIVE_UPLOAD_TEMPDIR_KEY, result.path)
      )

  return result


def is_protected_tmp_path(path, root=None):
  root = os.path.abspath(root or tempfile.gettempdir())
  normalized = os.path.abspath(path)

  for name in PROTECTED_TMP_NAMES:
    protected = os.path.join(root, name)
    if normalized == protected or normalized.startswith(protected + os.sep):
      return True

  for prefix in PROTECTED_TMP_PREFIXES:
    if normalized.startswith(os.path.join(root, prefix)):
      return True

  return False


def can_remove_tmp_path(path, root=None):
  return not is_protected_tmp_path(path, root=root) and not os.path.islink(path)
