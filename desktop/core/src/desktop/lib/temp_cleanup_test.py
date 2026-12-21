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
import time
import logging
import threading
import subprocess
from io import StringIO

import pytest
from django.core.management import call_command

from desktop.conf import TEMP_CLEANUP
from desktop.lib import temp_cleanup, upload_lifecycle
from desktop.lib.temp_paths import ARCHIVE_TEMP_PREFIX
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR

DEAD_PID = 4000000


def _touch_old(path, hours=2):
  timestamp = time.time() - hours * 3600
  os.utime(path, (timestamp, timestamp))


def _write_newline_file(path):
  try:
    path.write_text('data\n')
  except OSError:
    pytest.skip('newline filenames are unavailable on this platform')


def _stub_non_archive_cleaners(monkeypatch):
  for name in (
    'cleanup_mako_dirs',
    'cleanup_vault_dirs',
    'cleanup_django_uploads',
    'cleanup_indexer_staging',
    'cleanup_indexer_config_dirs',
    'cleanup_legacy_indexer_config_dirs',
  ):
    monkeypatch.setattr(temp_cleanup, name, lambda **kwargs: [])


def _make_mako_dir(path, with_data=False):
  module = path / 'desktop'
  module.mkdir(parents=True)
  (module / 'login.mako.py').write_text('# compiled mako module\n')
  if with_data:
    (module / 'data.csv').write_text('col\n')


def test_cleanup_mako_dirs_removes_only_dead_processes(tmp_path):
  dead = tmp_path / ('hue_mako_%d_dead' % DEAD_PID)
  live = tmp_path / ('hue_mako_%d_live' % os.getpid())
  fresh = tmp_path / ('hue_mako_%d_fresh' % DEAD_PID)

  for directory in (dead, live, fresh):
    _make_mako_dir(directory)
  _touch_old(dead)
  _touch_old(live)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1)

  assert str(dead) in removed
  assert not dead.exists()
  assert live.exists()
  assert fresh.exists()


def test_cleanup_mako_dirs_removes_all_duplicates_for_dead_pid(tmp_path):
  duplicates = [tmp_path / ('hue_mako_%d_duplicate%d' % (DEAD_PID, index)) for index in range(3)]
  live = tmp_path / ('hue_mako_%d_live' % os.getpid())

  for directory in duplicates + [live]:
    _make_mako_dir(directory)
    _touch_old(directory)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1)

  assert sorted(removed) == sorted(str(directory) for directory in duplicates)
  assert all(not directory.exists() for directory in duplicates)
  assert live.exists()


def test_cleanup_legacy_mako_dirs_only_with_signature(tmp_path):
  legacy_mako = tmp_path / 'tmpabc123'
  unrelated = tmp_path / 'tmpdef456'
  mixed = tmp_path / 'tmpghi789'
  fresh = tmp_path / 'tmpjkl012'

  _make_mako_dir(legacy_mako)
  unrelated.mkdir()
  (unrelated / 'notes.txt').write_text('not a mako module\n')
  _make_mako_dir(mixed, with_data=True)
  _make_mako_dir(fresh)

  for directory in (legacy_mako, unrelated, mixed):
    _touch_old(directory)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1, clean_legacy=True)

  assert str(legacy_mako) in removed
  assert not legacy_mako.exists()
  assert unrelated.exists()
  assert mixed.exists()
  assert fresh.exists()


def test_legacy_mako_dirs_are_kept_without_legacy_flag(tmp_path):
  legacy_mako = tmp_path / 'tmpabc123'
  _make_mako_dir(legacy_mako)
  _touch_old(legacy_mako)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1, clean_legacy=False)

  assert removed == []
  assert legacy_mako.exists()


def test_cleanup_vault_dirs(tmp_path):
  dead = tmp_path / ('hue_vault_%d_dead' % DEAD_PID)
  live = tmp_path / ('hue_vault_%d_live' % os.getpid())
  fresh = tmp_path / ('hue_vault_%d_fresh' % DEAD_PID)

  for directory in (dead, live, fresh):
    directory.mkdir()
    (directory / 'ccache').write_text('credentials\n')
  _touch_old(dead)
  _touch_old(live)

  removed = temp_cleanup.cleanup_vault_dirs(str(tmp_path), ttl_hours=1)

  assert str(dead) in removed
  assert not dead.exists()
  assert live.exists()
  assert fresh.exists()


def test_cleanup_legacy_vault_dirs_without_pid(tmp_path):
  dead = tmp_path / 'hue_vault_legacy'
  fresh = tmp_path / 'hue_vault_legacy_fresh'
  foreign = tmp_path / 'tmpvaultlike'
  for directory in (dead, fresh, foreign):
    directory.mkdir()
    (directory / 'ccache').write_text('credentials\n')
  _touch_old(dead)
  _touch_old(foreign)

  removed = temp_cleanup.cleanup_vault_dirs(str(tmp_path), ttl_hours=1)

  assert str(dead) in removed
  assert not dead.exists()
  assert fresh.exists()
  assert foreign.exists()


def test_cleanup_legacy_empty_mako_dirs_only_with_explicit_flag(tmp_path):
  empty = tmp_path / 'tmpemptymako'
  nonempty = tmp_path / 'tmpnonemptymako'
  empty.mkdir()
  nonempty.mkdir()
  (nonempty / 'notes.txt').write_text('not mako\n')
  _touch_old(empty)
  _touch_old(nonempty)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1)
  assert removed == []
  assert empty.exists()

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1, clean_legacy_empty=True)

  assert str(empty) in removed
  assert not empty.exists()
  assert nonempty.exists()


def test_cleanup_archive_tempdir(tmp_path):
  archive = tmp_path / 'hue_uploads'
  old_dir = archive / (ARCHIVE_TEMP_PREFIX + 'extract-old')
  fresh_dir = archive / (ARCHIVE_TEMP_PREFIX + 'extract-fresh')
  old_file = archive / (ARCHIVE_TEMP_PREFIX + 'old_part')
  fresh_file = archive / (ARCHIVE_TEMP_PREFIX + 'fresh_part')
  foreign_dir = archive / 'foreign-dir'
  foreign_file = archive / 'foreign_file'

  for directory in (old_dir, fresh_dir, foreign_dir):
    directory.mkdir(parents=True)
    (directory / 'file').write_text('data\n')
  old_file.write_text('data\n')
  fresh_file.write_text('data\n')
  foreign_file.write_text('data\n')

  _touch_old(old_dir)
  _touch_old(old_dir / 'file')
  _touch_old(old_file)
  _touch_old(foreign_dir)
  _touch_old(foreign_file)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)

  assert not old_dir.exists()
  assert not old_file.exists()
  assert fresh_dir.exists()
  assert fresh_file.exists()
  assert foreign_dir.exists()
  assert foreign_file.exists()
  assert archive.exists()
  assert str(old_dir) in removed
  assert str(foreign_dir) not in removed
  assert str(foreign_file) not in removed


def test_cleanup_archive_tempdir_preserves_active_marker_group(tmp_path):
  archive = tmp_path / 'archive'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  part = archive / ('%s_0' % upload_id)
  part.write_text('data\n')
  _touch_old(part)
  upload_lifecycle.write_marker(
    str(archive), upload_id, 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice'
  )

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=0)

  assert part.exists()
  assert upload_lifecycle.read_marker(str(archive), upload_id) is not None
  assert removed == []


def test_cleanup_archive_tempdir_preserves_in_flight_temp_file(tmp_path):
  archive = tmp_path / 'archive'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  temp_file = archive / ('%s%s_0.random.tmp' % (ARCHIVE_TEMP_PREFIX, upload_id))
  temp_file.write_text('partial\n')
  _touch_old(temp_file)
  upload_lifecycle.write_marker(
    str(archive), upload_id, 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice'
  )

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=0)

  assert temp_file.exists()
  assert removed == []


def test_cleanup_archive_tempdir_removes_stale_marker_group(tmp_path):
  archive = tmp_path / 'archive'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  part = archive / ('%s_0' % upload_id)
  part.write_text('data\n')
  _touch_old(part)
  stale_time = time.time() - 3600
  upload_lifecycle.write_marker(
    str(archive), upload_id, 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice', now=stale_time
  )

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, active_lease_seconds=60)

  assert str(part) in removed
  assert not part.exists()
  assert upload_lifecycle.read_marker(str(archive), upload_id) is None


def test_cleanup_archive_tempdir_never_removes_marker_directory(tmp_path):
  archive = tmp_path / 'archive'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  upload_lifecycle.write_marker(
    str(archive), upload_id, 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice'
  )
  marker_directory = upload_lifecycle.marker_dir(str(archive))
  _touch_old(marker_directory)

  temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=0, clean_legacy=True)

  assert os.path.isdir(marker_directory)
  assert upload_lifecycle.read_marker(str(archive), upload_id) is not None


def test_cleanup_archive_tempdir_legacy_requires_explicit_flag(tmp_path):
  archive = tmp_path / 'hue_uploads'
  legacy_dir = archive / 'extract-old'
  legacy_dir.mkdir(parents=True)
  (legacy_dir / 'file').write_text('data\n')
  _touch_old(legacy_dir)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)
  assert legacy_dir.exists()
  assert str(legacy_dir) not in removed

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, clean_legacy=True)
  assert not legacy_dir.exists()
  assert str(legacy_dir) in removed


def test_cleanup_archive_tempdir_refuses_system_tempdir(tmp_path, monkeypatch):
  monkeypatch.setattr(temp_cleanup.tempfile, 'gettempdir', lambda: str(tmp_path))
  old_dir = tmp_path / (ARCHIVE_TEMP_PREFIX + 'old')
  old_dir.mkdir()
  (old_dir / 'file').write_text('data\n')
  _touch_old(old_dir)

  removed = temp_cleanup.cleanup_archive_tempdir(str(tmp_path), ttl_hours=1, clean_legacy=True)

  assert removed == []
  assert old_dir.exists()


def test_dry_run_does_not_delete(tmp_path):
  dead = tmp_path / ('hue_mako_%d_dead' % DEAD_PID)
  _make_mako_dir(dead)
  _touch_old(dead)

  removed = temp_cleanup.cleanup_mako_dirs(str(tmp_path), ttl_hours=1, dry_run=True)

  assert str(dead) in removed
  assert dead.exists()


def test_symlinks_are_not_followed(tmp_path):
  outside = tmp_path / 'outside'
  outside.mkdir()
  (outside / 'keep.txt').write_text('keep\n')

  root = tmp_path / 'tmpdir'
  root.mkdir()
  link = root / ('hue_mako_%d_link' % DEAD_PID)
  os.symlink(str(outside), str(link))

  temp_cleanup.cleanup_mako_dirs(str(root), ttl_hours=1)

  assert (outside / 'keep.txt').exists()
  assert os.path.islink(str(link))


def test_matching_file_symlinks_are_not_removed(tmp_path):
  target = tmp_path / 'target'
  target.write_text('keep\n')
  link = tmp_path / 'tmpabc.upload.txt'
  try:
    os.symlink(str(target), str(link))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  removed = temp_cleanup.cleanup_django_uploads(str(tmp_path), ttl_hours=1)

  assert not removed
  assert os.path.islink(str(link))
  assert target.exists()


def test_archive_symlinks_are_unlinked_without_following(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  target = tmp_path / 'target'
  target.write_text('keep\n')
  link = archive / (ARCHIVE_TEMP_PREFIX + 'link')
  try:
    os.symlink(str(target), str(link))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  timestamp = time.time() - 2 * 3600
  os.utime(str(link), (timestamp, timestamp), follow_symlinks=False)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)

  assert str(link) in removed
  assert not os.path.lexists(str(link))
  assert target.exists()


def test_is_server_process():
  assert temp_cleanup.is_server_process(['hue', 'runserver'])
  assert temp_cleanup.is_server_process(['hue', 'rungunicornserver'])
  assert temp_cleanup.is_server_process(['hue', 'runcpserver'])
  assert not temp_cleanup.is_server_process(['hue', 'migrate'])
  assert not temp_cleanup.is_server_process(['hue'])


@pytest.mark.skipif(temp_cleanup.fcntl is None, reason='fcntl is unavailable on this platform')
def test_run_cleanup_locked_skips_when_lock_is_held(tmp_path, monkeypatch):
  calls = []
  monkeypatch.setattr(
    temp_cleanup,
    'run_cleanup',
    lambda **kwargs: calls.append(kwargs) or {
      'mako': [],
      'vault': [],
      'archive': [],
      'django_uploads': [],
      'indexer_staging': [],
      'indexer_config': [],
      'legacy_indexer_config': [],
    },
  )

  lock_path = str(tmp_path / 'cleanup.lock')
  file_descriptor = temp_cleanup._acquire_lock(lock_path)
  try:
    assert temp_cleanup.run_cleanup_locked(lock_path=lock_path) is None
    assert calls == []
  finally:
    temp_cleanup._release_lock(file_descriptor)

  result = temp_cleanup.run_cleanup_locked(lock_path=lock_path)

  assert result == {
    'mako': [],
    'vault': [],
    'archive': [],
    'django_uploads': [],
    'indexer_staging': [],
    'indexer_config': [],
    'legacy_indexer_config': [],
  }
  assert len(calls) == 1


def test_run_cleanup_loop_runs_until_stop(monkeypatch):
  calls = []
  first_run = threading.Event()

  def fake_cleanup_locked(**kwargs):
    calls.append(kwargs)
    first_run.set()
    return {'mako': [], 'vault': [], 'archive': []}

  monkeypatch.setattr(temp_cleanup, 'run_cleanup_locked', fake_cleanup_locked)
  stop_event = threading.Event()
  thread = threading.Thread(
    target=temp_cleanup.run_cleanup_loop,
    kwargs={'interval_seconds': 0.01, 'stop_event': stop_event},
    daemon=True,
  )

  thread.start()
  assert first_run.wait(1)
  stop_event.set()
  thread.join(1)

  assert not thread.is_alive()
  assert len(calls) >= 1


@pytest.mark.skipif(temp_cleanup.fcntl is None, reason='fcntl is unavailable on this platform')
def test_run_cleanup_locked_skips_when_lock_cannot_be_opened():
  assert temp_cleanup.run_cleanup_locked(lock_path='/nonexistent/hue-temp-cleanup.lock') is None


def test_in_process_is_disabled_by_default():
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  in_process = TEMP_CLEANUP.IN_PROCESS.set_for_testing(False)
  try:
    assert temp_cleanup.start_if_server_process(['hue', 'rungunicornserver']) is None
  finally:
    in_process()
    enabled()


def test_cleanup_archive_tempdir_keeps_active_chunk_group(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  old_part = archive / ('%s_0' % upload_id)
  fresh_part = archive / ('%s_1' % upload_id)
  old_other = archive / 'old_other'
  fresh_other = archive / 'fresh_other'

  old_part.write_text('part\n')
  fresh_part.write_text('part\n')
  old_other.write_text('old\n')
  fresh_other.write_text('fresh\n')
  _touch_old(old_part)
  _touch_old(old_other)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)

  assert old_part.exists()
  assert fresh_part.exists()
  assert old_other.exists()
  assert fresh_other.exists()
  assert str(old_other) not in removed
  assert str(old_part) not in removed


def test_cleanup_archive_tempdir_removes_old_chunk_group(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  part_0 = archive / ('%s_0' % upload_id)
  part_1 = archive / ('%s_1' % upload_id)

  part_0.write_text('part\n')
  part_1.write_text('part\n')
  _touch_old(part_0)
  _touch_old(part_1)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)

  assert not part_0.exists()
  assert not part_1.exists()
  assert str(part_0) in removed
  assert str(part_1) in removed


def test_cleanup_django_uploads_only_removes_upload_files(tmp_path):
  old_upload = tmp_path / 'tmpabc.upload.txt'
  fresh_upload = tmp_path / 'tmpdef.upload.csv'
  unrelated = tmp_path / 'tmpabc'
  old_upload.write_text('data\n')
  fresh_upload.write_text('data\n')
  unrelated.write_text('keep\n')
  _touch_old(old_upload)
  _touch_old(unrelated)

  removed = temp_cleanup.cleanup_django_uploads(str(tmp_path), ttl_hours=1)

  assert not old_upload.exists()
  assert fresh_upload.exists()
  assert unrelated.exists()
  assert str(old_upload) in removed


def test_cleanup_django_uploads_keeps_newline_suffix(tmp_path):
  old_upload = tmp_path / 'tmpabc.upload\n'
  _write_newline_file(old_upload)
  _touch_old(old_upload)

  removed = temp_cleanup.cleanup_django_uploads(str(tmp_path), ttl_hours=1)

  assert old_upload.exists()
  assert str(old_upload) not in removed


def test_cleanup_indexer_staging_only_removes_hue_staging(tmp_path):
  old_new = tmp_path / 'hue_indexer_alice_11111111-2222-3333-4444-555555555555:data;abc.csv'
  fresh_new = tmp_path / 'hue_indexer_alice_11111111-2222-3333-4444-555555555555:data;def.csv'
  old_legacy = tmp_path / 'alice_11111111-2222-3333-4444-555555555555:data;ghi.csv'
  unrelated = tmp_path / 'alice_notes.csv'
  for path in (old_new, fresh_new, old_legacy, unrelated):
    path.write_text('data\n')
  _touch_old(old_new)
  _touch_old(old_legacy)
  _touch_old(unrelated)

  removed = temp_cleanup.cleanup_indexer_staging(str(tmp_path), ttl_hours=1)

  assert not old_new.exists()
  assert fresh_new.exists()
  assert not old_legacy.exists()
  assert unrelated.exists()
  assert str(old_new) in removed
  assert str(old_legacy) in removed


def test_cleanup_indexer_staging_keeps_newline_suffix(tmp_path):
  old_new = tmp_path / 'hue_indexer_alice_11111111-2222-3333-4444-555555555555:data;abc.csv\n'
  _write_newline_file(old_new)
  _touch_old(old_new)

  removed = temp_cleanup.cleanup_indexer_staging(str(tmp_path), ttl_hours=1)

  assert old_new.exists()
  assert str(old_new) not in removed


def test_cleanup_indexer_config_dirs_only_removes_hue_prefix(tmp_path):
  old_config = tmp_path / 'hue_indexer_cfg_old'
  fresh_config = tmp_path / 'hue_indexer_cfg_fresh'
  unrelated = tmp_path / 'tmp_other'
  for directory in (old_config, fresh_config, unrelated):
    directory.mkdir()
  _touch_old(old_config)
  _touch_old(unrelated)

  removed = temp_cleanup.cleanup_indexer_config_dirs(str(tmp_path), ttl_hours=1)

  assert not old_config.exists()
  assert fresh_config.exists()
  assert unrelated.exists()
  assert str(old_config) in removed


def test_cleanup_legacy_indexer_config_dirs_by_signature(tmp_path):
  old_config = tmp_path / 'tmplegacyconfig'
  fresh_config = tmp_path / 'tmplegacyconfigfresh'
  foreign = tmp_path / 'tmpforeignconfig'
  for directory in (old_config, fresh_config, foreign):
    (directory / 'solr_configs' / 'conf').mkdir(parents=True)
    (directory / 'solr_configs' / 'conf' / 'solrconfig.xml').write_text('<config/>\n')
  _touch_old(old_config)
  _touch_old(old_config / 'solr_configs' / 'conf' / 'solrconfig.xml')
  _touch_old(foreign)
  (foreign / 'solr_configs' / 'conf' / 'solrconfig.xml').unlink()

  removed = temp_cleanup.cleanup_legacy_indexer_config_dirs(str(tmp_path), ttl_hours=1)

  assert str(old_config) in removed
  assert not old_config.exists()
  assert fresh_config.exists()
  assert foreign.exists()


def test_run_cleanup_includes_new_categories(monkeypatch, tmp_path):
  calls = {}
  archive_calls = []
  archive = tmp_path / 'archive'
  archive.mkdir()
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(archive))

  monkeypatch.setattr(temp_cleanup, 'cleanup_mako_dirs', lambda **kwargs: calls.setdefault('mako', []))
  monkeypatch.setattr(temp_cleanup, 'cleanup_vault_dirs', lambda **kwargs: calls.setdefault('vault', []))
  monkeypatch.setattr(
    temp_cleanup,
    'cleanup_archive_tempdir',
    lambda *args, **kwargs: archive_calls.append(kwargs) or calls.setdefault('archive', []),
  )
  monkeypatch.setattr(temp_cleanup, 'cleanup_django_uploads', lambda **kwargs: calls.setdefault('django_uploads', []))
  monkeypatch.setattr(temp_cleanup, 'cleanup_indexer_staging', lambda **kwargs: calls.setdefault('indexer_staging', []))
  monkeypatch.setattr(temp_cleanup, 'cleanup_indexer_config_dirs', lambda **kwargs: calls.setdefault('indexer_config', []))
  monkeypatch.setattr(temp_cleanup, 'cleanup_legacy_indexer_config_dirs', lambda **kwargs: calls.setdefault('legacy_indexer_config', []))

  try:
    result = temp_cleanup.run_cleanup(
      ttl_hours=1,
      dry_run=False,
      clean_legacy=False,
      clean_legacy_indexer_config=True,
      clean_legacy_archive=True,
      clean_malformed_chunk_files=True,
    )
  finally:
    reset()

  assert set(result) == {
    'mako',
    'vault',
    'archive',
    'upload_markers',
    'django_uploads',
    'indexer_staging',
    'indexer_config',
    'legacy_indexer_config',
    'archive_status',
    'archive_tempdir',
    'archive_errors',
  }
  assert set(calls) == {
    'mako',
    'vault',
    'archive',
    'django_uploads',
    'indexer_staging',
    'indexer_config',
    'legacy_indexer_config',
  }
  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_CLEANED
  assert result['archive_tempdir'] == os.path.realpath(str(archive))
  assert archive_calls[0]['clean_legacy'] is True
  assert archive_calls[0]['clean_malformed_chunks'] is True


def test_clean_malformed_chunk_files_default_disabled():
  reset = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(present=False)
  try:
    assert TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.get() is False
  finally:
    reset()


def _patch_non_archive_cleanups(monkeypatch):
  for name in (
    'cleanup_mako_dirs',
    'cleanup_vault_dirs',
    'cleanup_django_uploads',
    'cleanup_indexer_staging',
    'cleanup_indexer_config_dirs',
    'cleanup_legacy_indexer_config_dirs',
  ):
    monkeypatch.setattr(temp_cleanup, name, lambda **kwargs: [])


def test_run_cleanup_defaults_malformed_chunk_cleanup_to_disabled(monkeypatch):
  archive_calls = []
  _patch_non_archive_cleanups(monkeypatch)
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: archive_calls.append(kwargs) or [])

  reset = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(False)
  try:
    temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert archive_calls[0]['clean_malformed_chunks'] is False


def test_run_cleanup_uses_config_for_malformed_chunk_cleanup(monkeypatch):
  archive_calls = []
  _patch_non_archive_cleanups(monkeypatch)
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: archive_calls.append(kwargs) or [])

  reset = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(True)
  try:
    temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert archive_calls[0]['clean_malformed_chunks'] is True


def test_run_cleanup_explicit_false_overrides_malformed_chunk_config(monkeypatch):
  archive_calls = []
  _patch_non_archive_cleanups(monkeypatch)
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: archive_calls.append(kwargs) or [])

  reset = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(True)
  try:
    temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False, clean_malformed_chunk_files=False)
  finally:
    reset()

  assert archive_calls[0]['clean_malformed_chunks'] is False


def test_run_cleanup_locked_forwards_malformed_chunk_flag(monkeypatch):
  calls = []
  monkeypatch.setattr(temp_cleanup, '_acquire_lock', lambda path: 1)
  monkeypatch.setattr(temp_cleanup, '_release_lock', lambda file_descriptor: None)
  monkeypatch.setattr(temp_cleanup, 'run_cleanup', lambda **kwargs: calls.append(kwargs) or {})

  assert temp_cleanup.run_cleanup_locked(clean_malformed_chunk_files=True) == {}
  assert calls[0]['clean_malformed_chunk_files'] is True


def test_run_cleanup_loop_forwards_malformed_chunk_flag(monkeypatch):
  calls = []
  first_run = threading.Event()

  def fake_cleanup_locked(**kwargs):
    calls.append(kwargs)
    first_run.set()
    return {}

  monkeypatch.setattr(temp_cleanup, 'run_cleanup_locked', fake_cleanup_locked)
  stop_event = threading.Event()
  thread = threading.Thread(
    target=temp_cleanup.run_cleanup_loop,
    kwargs={
      'interval_seconds': 0.01,
      'stop_event': stop_event,
      'clean_malformed_chunk_files': True,
    },
    daemon=True,
  )
  thread.start()
  assert first_run.wait(1)
  stop_event.set()
  thread.join(1)

  assert len(calls) >= 1
  assert calls[0]['clean_malformed_chunk_files'] is True
  assert not thread.is_alive()


def test_temp_cleanup_service_forwards_malformed_chunk_flag(monkeypatch, tmp_path):
  calls = []
  monkeypatch.setattr(temp_cleanup, 'run_cleanup_locked', lambda **kwargs: calls.append(kwargs))
  service = temp_cleanup.TempCleanupService(
    interval_seconds=60,
    ttl_hours=1,
    dry_run=False,
    clean_legacy=False,
    clean_malformed_chunk_files=True,
    lock_path=str(tmp_path / 'cleanup.lock'),
  )

  service._run_once()

  assert calls[0]['clean_malformed_chunk_files'] is True


def test_temp_cleanup_service_default_resolves_malformed_chunk_config(monkeypatch, tmp_path):
  calls = []
  monkeypatch.setattr(temp_cleanup, 'run_cleanup_locked', lambda **kwargs: calls.append(kwargs))
  service = temp_cleanup.TempCleanupService(
    interval_seconds=60,
    ttl_hours=1,
    dry_run=False,
    clean_legacy=False,
    lock_path=str(tmp_path / 'cleanup.lock'),
  )

  service._run_once()

  assert calls[0]['clean_malformed_chunk_files'] is None


def test_start_temp_cleanup_service_passes_malformed_chunk_flag(monkeypatch):
  captured = {}

  class FakeService:
    def __init__(self, **kwargs):
      captured.update(kwargs)

    def start(self):
      pass

    def is_alive(self):
      return False

  monkeypatch.setattr(temp_cleanup, 'TempCleanupService', FakeService)
  monkeypatch.setattr(temp_cleanup, '_service', None)
  resets = [
    TEMP_CLEANUP.ENABLED.set_for_testing(True),
    TEMP_CLEANUP.IN_PROCESS.set_for_testing(True),
    TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(True),
  ]
  try:
    temp_cleanup.start_temp_cleanup_service()
  finally:
    for reset in reversed(resets):
      reset()

  assert captured['clean_malformed_chunk_files'] is True


def _fake_cleanup_result():
  return {
    'mako': [],
    'vault': [],
    'archive': [],
    'django_uploads': [],
    'indexer_staging': [],
    'indexer_config': [],
    'legacy_indexer_config': [],
  }


def test_temp_cleanup_command_malformed_chunks_flag(monkeypatch):
  calls = []
  monkeypatch.setattr(
    'desktop.management.commands.temp_cleanup.run_cleanup_locked',
    lambda **kwargs: calls.append(kwargs) or _fake_cleanup_result(),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  configured = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(False)
  output = StringIO()
  try:
    call_command('temp_cleanup', '--malformed-chunks', stdout=output)
  finally:
    configured()
    enabled()

  assert calls[0]['clean_malformed_chunk_files'] is True
  assert 'malformed_chunks=True' in output.getvalue()


def test_temp_cleanup_command_malformed_chunks_default_false(monkeypatch):
  calls = []
  monkeypatch.setattr(
    'desktop.management.commands.temp_cleanup.run_cleanup_locked',
    lambda **kwargs: calls.append(kwargs) or _fake_cleanup_result(),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  configured = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(False)
  output = StringIO()
  try:
    call_command('temp_cleanup', stdout=output)
  finally:
    configured()
    enabled()

  assert calls[0]['clean_malformed_chunk_files'] is False
  assert 'malformed_chunks=False' in output.getvalue()


def test_temp_cleanup_command_uses_config_for_malformed_chunks(monkeypatch):
  calls = []
  monkeypatch.setattr(
    'desktop.management.commands.temp_cleanup.run_cleanup_locked',
    lambda **kwargs: calls.append(kwargs) or _fake_cleanup_result(),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  configured = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(True)
  output = StringIO()
  try:
    call_command('temp_cleanup', stdout=output)
  finally:
    configured()
    enabled()

  assert calls[0]['clean_malformed_chunk_files'] is True
  assert 'malformed_chunks=True' in output.getvalue()


def test_temp_cleanup_command_malformed_chunks_loop_flag(monkeypatch):
  calls = []
  monkeypatch.setattr(
    'desktop.management.commands.temp_cleanup.run_cleanup_loop',
    lambda **kwargs: calls.append(kwargs),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  configured = TEMP_CLEANUP.CLEAN_MALFORMED_CHUNK_FILES.set_for_testing(False)
  output = StringIO()
  try:
    call_command('temp_cleanup', '--loop', '--malformed-chunks', stdout=output)
    call_command('temp_cleanup', '--loop', stdout=output)
  finally:
    configured()
    enabled()

  assert calls[0]['clean_malformed_chunk_files'] is True
  assert calls[1]['clean_malformed_chunk_files'] is False


def test_run_cleanup_skips_archive_category_when_disabled(monkeypatch):
  calls = []

  for name in (
    'cleanup_mako_dirs',
    'cleanup_vault_dirs',
    'cleanup_django_uploads',
    'cleanup_indexer_staging',
    'cleanup_indexer_config_dirs',
    'cleanup_legacy_indexer_config_dirs',
  ):
    monkeypatch.setattr(temp_cleanup, name, lambda **kwargs: [])
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: calls.append(kwargs) or [])

  disabled = TEMP_CLEANUP.CLEAN_ARCHIVE_TEMPDIR.set_for_testing(False)
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    disabled()

  assert result['archive'] == []
  assert result['upload_markers'] == []
  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_DISABLED
  assert result['archive_tempdir'] is None
  assert result['archive_errors'] == []
  assert calls == []


def _fake_cleanup_result(**overrides):
  result = {
    'mako': [],
    'vault': [],
    'archive': [],
    'upload_markers': [],
    'django_uploads': [],
    'indexer_staging': [],
    'indexer_config': [],
    'legacy_indexer_config': [],
    'archive_status': temp_cleanup.ARCHIVE_STATUS_CLEANED,
    'archive_tempdir': '/tmp/archive',
    'archive_errors': [],
  }
  result.update(overrides)
  return result


def test_run_cleanup_skips_invalid_archive_tempdir(monkeypatch):
  _stub_non_archive_cleaners(monkeypatch)
  calls = []
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: calls.append((args, kwargs)) or [])
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert result['archive'] == []
  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_SKIPPED
  assert result['archive_tempdir'] is None
  assert result['archive_errors']
  assert calls == []


def test_run_cleanup_skips_system_tempdir(monkeypatch, tmp_path):
  _stub_non_archive_cleaners(monkeypatch)
  calls = []
  monkeypatch.setattr(temp_cleanup, 'cleanup_archive_tempdir', lambda *args, **kwargs: calls.append((args, kwargs)) or [])
  monkeypatch.setattr(temp_cleanup, '_is_system_tempdir', lambda path: True)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(tmp_path))
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert result['archive'] == []
  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_SKIPPED
  assert result['archive_errors'] == ['archive_upload_tempdir must not be the system temporary directory: %s' % result['archive_tempdir']]
  assert calls == []


def test_run_cleanup_cleans_valid_archive_tempdir(monkeypatch, tmp_path):
  _stub_non_archive_cleaners(monkeypatch)
  archive = tmp_path / 'archive'
  archive.mkdir()
  old = archive / (ARCHIVE_TEMP_PREFIX + 'old')
  old.write_text('data\n')
  _touch_old(old)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(archive))
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_CLEANED
  assert result['archive_tempdir'] == os.path.realpath(str(archive))
  assert str(old) in result['archive']
  assert not old.exists()


def test_run_cleanup_reports_stale_upload_markers(monkeypatch, tmp_path):
  _stub_non_archive_cleaners(monkeypatch)
  archive = tmp_path / 'archive'
  archive.mkdir()
  upload_id = '11111111-2222-3333-4444-555555555555'
  upload_lifecycle.write_marker(
    str(archive),
    upload_id,
    1,
    5,
    upload_lifecycle.STATE_ACTIVE,
    'alice',
    now=time.time() - 3600,
  )
  marker = upload_lifecycle.marker_path(str(archive), upload_id)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(archive))
  lease = TEMP_CLEANUP.ACTIVE_UPLOAD_LEASE_SECONDS.set_for_testing(60)
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()
    lease()

  assert result['upload_markers'] == [marker]
  assert upload_lifecycle.read_marker(str(archive), upload_id) is None


def test_run_cleanup_dry_run_reports_archive_path_and_count(monkeypatch, tmp_path):
  _stub_non_archive_cleaners(monkeypatch)
  archive = tmp_path / 'archive'
  archive.mkdir()
  old = archive / (ARCHIVE_TEMP_PREFIX + 'old')
  old.write_text('data\n')
  _touch_old(old)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(archive))
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=True)
  finally:
    reset()

  assert result['archive_status'] == temp_cleanup.ARCHIVE_STATUS_CLEANED
  assert result['archive_tempdir'] == os.path.realpath(str(archive))
  assert result['archive'] == [str(old)]
  assert old.exists()


def test_run_cleanup_does_not_touch_a_foreign_archive_tempdir(monkeypatch, tmp_path):
  _stub_non_archive_cleaners(monkeypatch)
  configured = tmp_path / 'configured'
  foreign = tmp_path / 'foreign'
  configured.mkdir()
  foreign.mkdir()
  configured_old = configured / (ARCHIVE_TEMP_PREFIX + 'configured')
  foreign_old = foreign / (ARCHIVE_TEMP_PREFIX + 'foreign')
  configured_old.write_text('data\n')
  foreign_old.write_text('data\n')
  _touch_old(configured_old)
  _touch_old(foreign_old)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(configured))
  try:
    result = temp_cleanup.run_cleanup(ttl_hours=1, dry_run=False)
  finally:
    reset()

  assert result['archive_tempdir'] == os.path.realpath(str(configured))
  assert not configured_old.exists()
  assert foreign_old.exists()


def test_log_archive_tempdir_configuration_logs_effective_paths(tmp_path, monkeypatch, caplog):
  logger = logging.getLogger(temp_cleanup.__name__)
  monkeypatch.setattr(logger, 'disabled', False)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(tmp_path))
  monkeypatch.setattr(temp_cleanup.tempfile, 'gettempdir', lambda: '/tmp/task7')
  try:
    with caplog.at_level(logging.INFO, logger=temp_cleanup.__name__):
      result = temp_cleanup.log_archive_tempdir_configuration()
  finally:
    reset()

  messages = [record.getMessage() for record in caplog.records if record.name == temp_cleanup.__name__]
  assert result.valid
  assert any('configured=' in message and 'TMPDIR=/tmp/task7' in message for message in messages)


def test_log_archive_tempdir_configuration_warns_for_missing_path(tmp_path, monkeypatch, caplog):
  logger = logging.getLogger(temp_cleanup.__name__)
  monkeypatch.setattr(logger, 'disabled', False)
  missing = tmp_path / 'missing'
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(missing))
  try:
    with caplog.at_level(logging.WARNING, logger=temp_cleanup.__name__):
      validation = temp_cleanup.log_archive_tempdir_configuration()
  finally:
    reset()

  messages = [record.getMessage() for record in caplog.records if record.name == temp_cleanup.__name__]
  assert not validation.valid
  assert any('will be created on first upload' in message for message in messages)
  assert not any('Invalid filebrowser.archive_upload_tempdir' in message for message in messages)


def test_log_archive_tempdir_configuration_creates_missing_on_request(tmp_path):
  missing = tmp_path / 'missing'
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(missing))
  try:
    validation = temp_cleanup.log_archive_tempdir_configuration(create=True)
  finally:
    reset()

  assert validation.valid
  assert missing.is_dir()


def test_log_archive_tempdir_configuration_logs_invalid_path(monkeypatch, caplog):
  logger = logging.getLogger(temp_cleanup.__name__)
  monkeypatch.setattr(logger, 'disabled', False)
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    with caplog.at_level(logging.ERROR, logger=temp_cleanup.__name__):
      result = temp_cleanup.log_archive_tempdir_configuration()
  finally:
    reset()

  messages = [record.getMessage() for record in caplog.records if record.name == temp_cleanup.__name__]
  assert not result.valid
  assert any('Invalid filebrowser.archive_upload_tempdir' in message for message in messages)


def test_command_reports_skipped_archive_tempdir(monkeypatch):
  from desktop.management.commands import temp_cleanup as temp_cleanup_command

  calls = []
  monkeypatch.setattr(temp_cleanup_command, 'log_archive_tempdir_configuration', lambda: calls.append(True))
  monkeypatch.setattr(
    temp_cleanup_command,
    'run_cleanup_locked',
    lambda **kwargs: _fake_cleanup_result(
      archive_status=temp_cleanup.ARCHIVE_STATUS_SKIPPED,
      archive_tempdir=None,
      archive_errors=['archive_upload_tempdir must be an absolute path'],
    ),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  try:
    output = StringIO()
    call_command('temp_cleanup', stdout=output)
  finally:
    enabled()

  text = output.getvalue()
  assert calls == [True]
  assert 'archive=skipped' in text
  assert 'archive_upload_tempdir must be an absolute path' in text


def test_command_dry_run_reports_archive_path_and_count(monkeypatch):
  from desktop.management.commands import temp_cleanup as temp_cleanup_command

  monkeypatch.setattr(temp_cleanup_command, 'log_archive_tempdir_configuration', lambda: None)
  monkeypatch.setattr(
    temp_cleanup_command,
    'run_cleanup_locked',
    lambda **kwargs: _fake_cleanup_result(archive=['a', 'b'], archive_tempdir='/tmp/archive'),
  )
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(True)
  try:
    output = StringIO()
    call_command('temp_cleanup', '--dry-run', stdout=output)
  finally:
    enabled()

  text = output.getvalue()
  assert 'archive_tempdir=/tmp/archive' in text
  assert 'archive=2' in text


def test_dry_run_does_not_delete_new_categories(tmp_path):
  old_upload = tmp_path / 'tmpabc.upload.txt'
  old_config = tmp_path / 'hue_indexer_cfg_old'
  old_upload.write_text('data\n')
  old_config.mkdir()
  _touch_old(old_upload)
  _touch_old(old_config)

  removed_uploads = temp_cleanup.cleanup_django_uploads(str(tmp_path), ttl_hours=1, dry_run=True)
  removed_config = temp_cleanup.cleanup_indexer_config_dirs(str(tmp_path), ttl_hours=1, dry_run=True)

  assert str(old_upload) in removed_uploads
  assert str(old_config) in removed_config
  assert old_upload.exists()
  assert old_config.exists()


def test_loop_command_exits_when_disabled():
  enabled = TEMP_CLEANUP.ENABLED.set_for_testing(False)
  try:
    output = StringIO()
    call_command('temp_cleanup', '--loop', stdout=output)
    assert 'disabled' in output.getvalue().lower()
  finally:
    enabled()


def test_desktop_ready_logs_archive_tempdir_for_server_processes(monkeypatch):
  from desktop.apps import DesktopConfig

  calls = []
  monkeypatch.setattr(temp_cleanup, 'is_server_process', lambda: True)
  monkeypatch.setattr(temp_cleanup, 'log_archive_tempdir_configuration', lambda **kwargs: calls.append(kwargs))
  monkeypatch.setattr(temp_cleanup, 'start_if_server_process', lambda: None)

  DesktopConfig.ready(None)

  assert calls == [{}]


def test_desktop_ready_skips_archive_log_for_non_server_processes(monkeypatch):
  from desktop.apps import DesktopConfig

  calls = []
  monkeypatch.setattr(temp_cleanup, 'is_server_process', lambda: False)
  monkeypatch.setattr(temp_cleanup, 'log_archive_tempdir_configuration', lambda: calls.append(True))
  monkeypatch.setattr(temp_cleanup, 'start_if_server_process', lambda: None)

  DesktopConfig.ready(None)

  assert calls == []


def test_zombie_process_is_not_alive():
  if not os.path.isdir('/proc'):
    pytest.skip('procfs is unavailable on this platform')

  child = subprocess.Popen(['/bin/true'])
  try:
    time.sleep(0.2)
    assert not temp_cleanup._is_process_alive(child.pid)
  finally:
    child.wait()


def test_cleanup_archive_tempdir_keeps_old_zero_part_in_shared_dir_by_default(tmp_path):
  shared = tmp_path / 'shared'
  shared.mkdir()
  zero_part = shared / '_0'
  zero_part.write_text('foreign body\n')
  _touch_old(zero_part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(shared), ttl_hours=1)

  assert str(zero_part) not in removed
  assert zero_part.exists()


def test_cleanup_archive_tempdir_removes_old_zero_part_with_opt_in(tmp_path):
  shared = tmp_path / 'shared'
  shared.mkdir()
  zero_part = shared / '_0'
  zero_part.write_text('old body\n')
  _touch_old(zero_part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(shared), ttl_hours=1, clean_malformed_chunks=True)

  assert str(zero_part) in removed
  assert not zero_part.exists()


def test_cleanup_archive_tempdir_keeps_fresh_zero_part(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  zero_part = archive / '_0'
  zero_part.write_text('fresh body\n')

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, clean_malformed_chunks=True)

  assert str(zero_part) not in removed
  assert zero_part.exists()


def test_cleanup_archive_tempdir_unlinks_zero_part_symlink(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  target = tmp_path / 'target'
  target.write_text('keep\n')
  zero_part = archive / '_0'
  try:
    os.symlink(str(target), str(zero_part))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  timestamp = time.time() - 2 * 3600
  try:
    os.utime(str(zero_part), (timestamp, timestamp), follow_symlinks=False)
  except (NotImplementedError, OSError):
    pytest.skip('setting symlink mtime is unavailable on this platform')

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, clean_malformed_chunks=True)

  assert str(zero_part) in removed
  assert not os.path.lexists(str(zero_part))
  assert target.exists()


def test_cleanup_archive_tempdir_refuses_zero_part_in_system_tempdir(tmp_path, monkeypatch):
  zero_part = tmp_path / '_0'
  zero_part.write_text('foreign body\n')
  _touch_old(zero_part)
  monkeypatch.setattr(temp_cleanup.tempfile, 'gettempdir', lambda: str(tmp_path))

  removed = temp_cleanup.cleanup_archive_tempdir(str(tmp_path), ttl_hours=1, clean_malformed_chunks=True)

  assert removed == []
  assert zero_part.exists()


def test_cleanup_archive_tempdir_refuses_root_with_malformed_flag(monkeypatch):
  scanned = []
  monkeypatch.setattr(temp_cleanup.os, 'scandir', lambda path: scanned.append(path))

  removed = temp_cleanup.cleanup_archive_tempdir(os.path.sep, ttl_hours=1, clean_malformed_chunks=True)

  assert removed == []
  assert scanned == []


def test_cleanup_archive_tempdir_dry_run_reports_zero_part(tmp_path, caplog):
  caplog.set_level('INFO')
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  zero_part = archive / '_0'
  zero_part.write_text('old body\n')
  _touch_old(zero_part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, dry_run=True, clean_malformed_chunks=True)

  assert str(zero_part) in removed
  assert zero_part.exists()
  assert 'malformed_orphan' in caplog.text


def test_cleanup_archive_tempdir_dry_run_does_not_report_zero_part_by_default(tmp_path, caplog):
  caplog.set_level('INFO')
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  zero_part = archive / '_0'
  zero_part.write_text('old body\n')
  _touch_old(zero_part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, dry_run=True)

  assert str(zero_part) not in removed
  assert zero_part.exists()
  assert 'malformed_orphan' not in caplog.text


def test_cleanup_archive_tempdir_keeps_newline_suffix_zero_part(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  zero_part = archive / '_0\n'
  _write_newline_file(zero_part)
  _touch_old(zero_part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, clean_malformed_chunks=True)

  assert str(zero_part) not in removed
  assert zero_part.exists()


def test_cleanup_archive_tempdir_keeps_newline_suffix_chunk_part(tmp_path):
  archive = tmp_path / 'hue_uploads'
  archive.mkdir()
  part = archive / '11111111-2222-3333-4444-555555555555_0\n'
  _write_newline_file(part)
  _touch_old(part)

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1)
  assert str(part) not in removed
  assert part.exists()

  removed = temp_cleanup.cleanup_archive_tempdir(str(archive), ttl_hours=1, clean_malformed_chunks=True)
  assert str(part) not in removed
  assert part.exists()
