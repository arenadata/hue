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
import json
import stat
import time

import pytest

from desktop.lib import upload_lifecycle as lifecycle

UPLOAD_ID = '11111111-2222-3333-4444-555555555555'
OTHER_UPLOAD_ID = '22222222-3333-4444-5555-666666666666'


def _write_marker(root, upload_id=UPLOAD_ID, user='alice', state=lifecycle.STATE_ACTIVE):
  return lifecycle.write_marker(
    str(root),
    upload_id,
    expected_parts=3,
    expected_size=30,
    state=state,
    user=user,
  )


def test_write_read_and_refresh_marker(tmp_path, monkeypatch):
  times = iter([1000.0, 1001.0])
  monkeypatch.setattr(lifecycle.time, 'time', lambda: next(times))

  created = _write_marker(tmp_path)

  assert created['upload_id'] == UPLOAD_ID
  assert created['state'] == lifecycle.STATE_ACTIVE
  assert created['created_at'] == 1000.0
  assert created['updated_at'] == 1000.0

  refreshed = lifecycle.refresh_marker(str(tmp_path), UPLOAD_ID, expected_parts=3, expected_size=30, user='alice')

  assert refreshed['created_at'] == 1000.0
  assert refreshed['updated_at'] == 1001.0
  assert lifecycle.read_marker(str(tmp_path), UPLOAD_ID)['updated_at'] == 1001.0


def test_invalid_upload_id_is_rejected_before_path_construction(tmp_path):
  with pytest.raises(ValueError):
    lifecycle.write_marker(str(tmp_path), '../escape', 1, 1, lifecycle.STATE_ACTIVE, 'alice')
  with pytest.raises(ValueError):
    lifecycle.read_marker(str(tmp_path), '../escape')
  with pytest.raises(ValueError):
    lifecycle.upload_lock(str(tmp_path), '../escape')


def test_owner_mismatch_is_rejected(tmp_path):
  _write_marker(tmp_path, user='alice')

  with pytest.raises(lifecycle.UploadOwnershipError):
    lifecycle.write_marker(str(tmp_path), UPLOAD_ID, 3, 30, lifecycle.STATE_ACTIVE, 'bob')
  with pytest.raises(lifecycle.UploadOwnershipError):
    lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'bob')

  assert lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'alice')['user'] == 'alice'


def test_terminal_marker_rejects_replay(tmp_path):
  _write_marker(tmp_path, user='alice')
  lifecycle.mark_completed(str(tmp_path), UPLOAD_ID, 'alice')

  assert lifecycle.read_marker(str(tmp_path), UPLOAD_ID)['state'] == lifecycle.STATE_COMPLETED

  with pytest.raises(lifecycle.UploadReplayError):
    lifecycle.write_marker(str(tmp_path), UPLOAD_ID, 3, 30, lifecycle.STATE_ACTIVE, 'alice')
  with pytest.raises(lifecycle.UploadReplayError):
    lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'alice')


def test_aborted_marker_can_be_retried_by_its_owner(tmp_path):
  _write_marker(tmp_path, user='alice')
  lifecycle.mark_aborted(str(tmp_path), UPLOAD_ID, 'alice')

  assert lifecycle.read_marker(str(tmp_path), UPLOAD_ID)['state'] == lifecycle.STATE_ABORTED
  assert lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'alice')['state'] == lifecycle.STATE_ABORTED
  reopened = lifecycle.write_marker(
    str(tmp_path), UPLOAD_ID, 3, 30, lifecycle.STATE_ACTIVE, 'alice'
  )
  assert reopened['state'] == lifecycle.STATE_ACTIVE


def test_aborted_marker_rejects_a_foreign_owner(tmp_path):
  _write_marker(tmp_path, user='alice')
  lifecycle.mark_aborted(str(tmp_path), UPLOAD_ID, 'alice')

  with pytest.raises(lifecycle.UploadOwnershipError):
    lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'bob')


def test_marker_write_is_atomic_and_private(tmp_path):
  _write_marker(tmp_path)

  marker_dir = lifecycle.marker_dir(str(tmp_path))
  marker_file = lifecycle.marker_path(str(tmp_path), UPLOAD_ID)

  assert stat.S_IMODE(os.stat(marker_dir).st_mode) == lifecycle.MARKER_DIR_MODE
  assert stat.S_IMODE(os.stat(marker_file).st_mode) == lifecycle.MARKER_FILE_MODE
  assert [name for name in os.listdir(marker_dir) if name.endswith('.tmp')] == []
  assert json.loads(open(marker_file, encoding='utf-8').read())['upload_id'] == UPLOAD_ID


def test_marker_lease_is_independent_of_cleanup_ttl(tmp_path):
  _write_marker(tmp_path)
  marker = lifecycle.read_marker(str(tmp_path), UPLOAD_ID)

  assert lifecycle.is_marker_active(marker, lease_seconds=10, now=marker['updated_at'] + 5)
  assert not lifecycle.is_marker_active(marker, lease_seconds=10, now=marker['updated_at'] + 20)


def test_corrupt_marker_falls_back_to_file_mtime(tmp_path):
  marker_dir = lifecycle.marker_dir(str(tmp_path), create=True)
  marker_file = os.path.join(marker_dir, '%s.json' % UPLOAD_ID)
  with open(marker_file, 'w', encoding='utf-8') as output:
    output.write('{not json')
  os.utime(marker_file, (1000.0, 1000.0))

  assert lifecycle.is_marker_active(None, lease_seconds=10, now=1005.0, path=marker_file)
  assert not lifecycle.is_marker_active(None, lease_seconds=10, now=1020.0, path=marker_file)


def test_validate_rejects_an_unreadable_marker(tmp_path):
  marker_dir = lifecycle.marker_dir(str(tmp_path), create=True)
  with open(os.path.join(marker_dir, '%s.json' % UPLOAD_ID), 'w', encoding='utf-8') as output:
    output.write('{not json')

  with pytest.raises(lifecycle.UploadLifecycleError):
    lifecycle.validate_upload_owner(str(tmp_path), UPLOAD_ID, 'alice')


def test_marker_dir_rejects_a_symlink(tmp_path):
  target = tmp_path / 'target'
  target.mkdir()
  try:
    os.symlink(str(target), str(tmp_path / lifecycle.UPLOAD_MARKER_DIR_NAME))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  with pytest.raises(lifecycle.UploadLifecycleError):
    lifecycle.marker_dir(str(tmp_path), create=True)


def test_marker_dir_is_private_and_repaired(tmp_path):
  marker_dir = lifecycle.marker_dir(str(tmp_path), create=True)
  assert stat.S_IMODE(os.stat(marker_dir).st_mode) == lifecycle.MARKER_DIR_MODE

  os.chmod(marker_dir, 0o755)
  lifecycle.marker_dir(str(tmp_path), create=True)

  assert stat.S_IMODE(os.stat(marker_dir).st_mode) == lifecycle.MARKER_DIR_MODE


def test_cleanup_stale_markers_dry_run_does_not_create_state(tmp_path):
  assert lifecycle.cleanup_stale_markers(str(tmp_path), 60, dry_run=True) == []
  assert not os.path.exists(lifecycle.marker_dir(str(tmp_path)))


def test_mark_completed_is_a_noop_without_a_marker(tmp_path):
  assert lifecycle.mark_completed(str(tmp_path), UPLOAD_ID, 'alice') is None
  assert not os.path.exists(lifecycle.marker_path(str(tmp_path), UPLOAD_ID))


def test_iter_markers_skips_symlinks_and_foreign_files(tmp_path):
  _write_marker(tmp_path)
  marker_dir = lifecycle.marker_dir(str(tmp_path))
  with open(os.path.join(marker_dir, 'notes.txt'), 'w', encoding='utf-8') as output:
    output.write('foreign')
  try:
    os.symlink(os.path.join(marker_dir, '%s.json' % UPLOAD_ID), os.path.join(marker_dir, '%s.json' % OTHER_UPLOAD_ID))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  markers = list(lifecycle.iter_markers(str(tmp_path)))

  assert [upload_id for upload_id, _path, _marker in markers] == [UPLOAD_ID]


@pytest.mark.skipif(lifecycle.fcntl is None, reason='fcntl is unavailable on this platform')
def test_cleanup_stale_markers_keeps_active_and_locked(tmp_path):
  _write_marker(tmp_path, UPLOAD_ID)
  stale_upload_id = '33333333-4444-5555-6666-777777777777'
  stale_time = time.time() - 3600
  lifecycle.write_marker(
    str(tmp_path), OTHER_UPLOAD_ID, 3, 30, lifecycle.STATE_ACTIVE, 'alice', now=stale_time
  )
  lifecycle.write_marker(
    str(tmp_path), stale_upload_id, 3, 30, lifecycle.STATE_ACTIVE, 'alice', now=stale_time
  )
  stale_marker = lifecycle.marker_path(str(tmp_path), stale_upload_id)

  with lifecycle.upload_lock(str(tmp_path), OTHER_UPLOAD_ID):
    removed = lifecycle.cleanup_stale_markers(str(tmp_path), lease_seconds=60)

  assert stale_marker in removed
  assert not os.path.exists(stale_marker)
  assert lifecycle.read_marker(str(tmp_path), UPLOAD_ID) is not None
  assert lifecycle.read_marker(str(tmp_path), OTHER_UPLOAD_ID) is not None


@pytest.mark.skipif(lifecycle.fcntl is None, reason='fcntl is unavailable on this platform')
def test_shared_locks_coexist_and_exclusive_nonblocking_reports_busy(tmp_path):
  with lifecycle.upload_lock(str(tmp_path), UPLOAD_ID, shared=True):
    with lifecycle.upload_lock(str(tmp_path), UPLOAD_ID, shared=True):
      pass

    with pytest.raises(lifecycle.UploadLockBusyError):
      lifecycle.upload_lock(str(tmp_path), UPLOAD_ID, blocking=False).acquire()

  with lifecycle.upload_lock(str(tmp_path), UPLOAD_ID, blocking=False):
    pass
