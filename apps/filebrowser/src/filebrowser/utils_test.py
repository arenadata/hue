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
import uuid

import pytest

from desktop.lib import upload_lifecycle
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR
from filebrowser.utils import (
  UploadPartError,
  calculate_total_size,
  cleanup_upload_chunks,
  cleanup_upload_part,
  generate_chunks,
  get_archive_upload_tempdir,
  get_expected_chunk_part_size,
  get_upload_part_path,
  get_upload_part_paths,
  get_upload_part_size,
  validate_chunk_destination,
  validate_chunk_filename,
  validate_total_parts,
  validate_upload_part,
)


def _write_parts(upload_id, total_parts, size=1024):
  directory = ARCHIVE_UPLOAD_TEMPDIR.get()
  os.makedirs(directory, exist_ok=True)
  for index in range(total_parts):
    with open(os.path.join(directory, '%s_%d' % (upload_id, index)), 'wb') as output:
      output.write(b'x' * size)


def _part_paths(upload_id, total_parts):
  return [os.path.join(ARCHIVE_UPLOAD_TEMPDIR.get(), '%s_%d' % (upload_id, index)) for index in range(total_parts)]


def test_cleanup_upload_chunks_removes_all_parts():
  upload_id = str(uuid.uuid4())
  _write_parts(upload_id, 2)

  cleanup_upload_chunks(upload_id, 2)

  assert not any(os.path.exists(path) for path in _part_paths(upload_id, 2))


def test_generate_chunks_cleans_parts_when_consumer_closes_early():
  upload_id = str(uuid.uuid4())
  _write_parts(upload_id, 2, size=1024 * 1024 + 1)

  generator = generate_chunks(upload_id, 2, default_write_size=1024 * 1024)
  next(generator)
  generator.close()

  assert not any(os.path.exists(path) for path in _part_paths(upload_id, 2))


@pytest.mark.parametrize('upload_id', ['../x', 'a/b', 'a_b', 'abc\n', ''])
def test_get_upload_part_paths_rejects_unsafe_upload_ids(upload_id):
  with pytest.raises(ValueError):
    get_upload_part_paths(upload_id, 1)


@pytest.mark.parametrize('totalparts', [0, -1])
def test_get_upload_part_paths_rejects_invalid_part_counts(totalparts):
  with pytest.raises(ValueError):
    get_upload_part_paths(str(uuid.uuid4()), totalparts)


@pytest.mark.parametrize('totalparts', [1, 10000, 10001])
def test_validate_total_parts_accepts_positive_ints(totalparts):
  assert validate_total_parts(totalparts) == totalparts


def test_get_upload_part_paths_accepts_more_than_old_limit():
  upload_id = str(uuid.uuid4())

  paths = get_upload_part_paths(upload_id, 10001)

  assert len(paths) == 10001
  assert paths[-1].endswith(f'{upload_id}_10000')


def test_calculate_total_size_rejects_unsafe_upload_id():
  with pytest.raises(ValueError):
    calculate_total_size('../x', 1)


def test_cleanup_upload_chunks_ignores_unsafe_upload_id():
  cleanup_upload_chunks('../x', 1)
  cleanup_upload_chunks(str(uuid.uuid4()), 0)


@pytest.fixture
def archive_dir(tmp_path):
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(tmp_path))
  try:
    yield tmp_path
  finally:
    reset()


def test_cleanup_upload_chunks_checks_the_owner(archive_dir):
  upload_id = str(uuid.uuid4())
  _write_parts(upload_id, 1)
  upload_lifecycle.write_marker(
    str(archive_dir), upload_id, 1, 1024, upload_lifecycle.STATE_ACTIVE, 'alice'
  )

  cleanup_upload_chunks(upload_id, 1, user='bob')
  assert os.path.exists(_part_paths(upload_id, 1)[0])

  cleanup_upload_chunks(upload_id, 1, user='alice')
  assert not os.path.exists(_part_paths(upload_id, 1)[0])


def test_get_archive_upload_tempdir_rejects_invalid_config():
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    with pytest.raises(ValueError, match='archive_upload_tempdir'):
      get_archive_upload_tempdir()
    with pytest.raises(ValueError, match='archive_upload_tempdir'):
      get_upload_part_path(str(uuid.uuid4()), 0)
  finally:
    reset()


def test_get_archive_upload_tempdir_creates_a_valid_missing_path(tmp_path):
  missing = tmp_path / 'missing'
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(missing))
  try:
    resolved = get_archive_upload_tempdir(create=True)
  finally:
    reset()

  assert resolved == os.path.realpath(str(missing))
  assert missing.is_dir()


@pytest.mark.parametrize(
  'destination',
  [
    '/tmp/adh9734',
    'hdfs://namenode/tmp',
    's3a://bucket/tmp',
    'abfs://container/tmp',
    'ofs://volume/bucket',
    'local://tmp',
    's3a:/bucket',
  ],
)
def test_validate_chunk_destination_accepts_supported_destinations(destination):
  assert validate_chunk_destination(destination) == destination


@pytest.mark.parametrize(
  'destination',
  ['', None, 'http://evil.example/path', 'file:///tmp/x', 'gs://bucket/tmp', 'relative/path', 'javascript:alert(1)'],
)
def test_validate_chunk_destination_rejects_invalid_destinations(destination):
  with pytest.raises(ValueError):
    validate_chunk_destination(destination)


@pytest.mark.parametrize('filename', ['data.csv', 'данные.csv', 'a b.txt', 'file_1.bin'])
def test_validate_chunk_filename_accepts_safe_names(filename):
  assert validate_chunk_filename(filename) == filename


@pytest.mark.parametrize('filename', ['', None, '.', '..', '../x', 'a/b', 'a\\b', 'a\x00b'])
def test_validate_chunk_filename_rejects_unsafe_names(filename):
  with pytest.raises(ValueError):
    validate_chunk_filename(filename)


def test_get_upload_part_size_returns_regular_file_size(archive_dir):
  upload_id = str(uuid.uuid4())
  part_path = archive_dir / f'{upload_id}_0'
  part_path.write_bytes(b'hello')

  assert get_upload_part_size(upload_id, 1, 0) == 5


def test_get_upload_part_size_returns_none_for_missing_or_unsafe_entries(archive_dir):
  upload_id = str(uuid.uuid4())

  assert get_upload_part_size(upload_id, 1, 0) is None

  (archive_dir / f'{upload_id}_0').mkdir()
  assert get_upload_part_size(upload_id, 1, 0) is None

  target = archive_dir / 'target'
  target.write_bytes(b'hello')
  try:
    os.symlink(str(target), str(archive_dir / f'{upload_id}_1'))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')
  assert get_upload_part_size(upload_id, 2, 1) is None


def test_calculate_total_size_ignores_symlink_parts(archive_dir):
  upload_id = str(uuid.uuid4())
  target = archive_dir / 'target'
  target.write_bytes(b'secret')
  try:
    os.symlink(str(target), str(archive_dir / f'{upload_id}_0'))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  assert calculate_total_size(upload_id, 1) == 0


def test_generate_chunks_does_not_follow_symlink_parts(archive_dir):
  upload_id = str(uuid.uuid4())
  target = archive_dir / 'target'
  target.write_bytes(b'secret')
  link = archive_dir / f'{upload_id}_0'
  try:
    os.symlink(str(target), str(link))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')

  with pytest.raises(OSError):
    list(generate_chunks(upload_id, 1))

  assert target.exists()
  assert not os.path.lexists(str(link))


def test_validate_upload_part_reports_missing_and_wrong_size(archive_dir):
  upload_id = str(uuid.uuid4())

  with pytest.raises(UploadPartError):
    validate_upload_part(upload_id, 1, 0, 5)

  (archive_dir / f'{upload_id}_0').write_bytes(b'hi')
  with pytest.raises(UploadPartError):
    validate_upload_part(upload_id, 1, 0, 5)
  assert validate_upload_part(upload_id, 1, 0, 2) == 2


def test_get_expected_chunk_part_size_uses_chunk_size_when_positive():
  assert get_expected_chunk_part_size(50, 100) == 50
  assert get_expected_chunk_part_size(0, 100) == 100
  assert get_expected_chunk_part_size(0, 0) == 0


def test_cleanup_upload_part_removes_only_stored_part(archive_dir):
  upload_id = str(uuid.uuid4())
  part = archive_dir / f'{upload_id}_0'
  part.write_bytes(b'part-0')
  (archive_dir / f'{upload_id}_1').write_bytes(b'part-1')
  part_stat = os.lstat(part)
  part_info = {
    'path': str(part),
    'size': 6,
    'device': part_stat.st_dev,
    'inode': part_stat.st_ino,
    'upload_id': upload_id,
    'part_index': 0,
  }

  cleanup_upload_part(part_info)

  assert not part.exists()
  assert (archive_dir / f'{upload_id}_1').read_bytes() == b'part-1'


def test_cleanup_upload_part_ignores_missing_and_malformed_metadata(archive_dir):
  upload_id = str(uuid.uuid4())
  part = archive_dir / f'{upload_id}_0'
  part.write_bytes(b'part')
  victim_name = f'cleanup-upload-part-victim-{uuid.uuid4()}'
  victim = archive_dir.parent / f'{victim_name}_0'
  victim.write_bytes(b'victim')

  for part_info in (
    None,
    {},
    {'upload_id': '', 'part_index': 0},
    {'upload_id': f'../{victim_name}', 'part_index': 0},
    {'upload_id': upload_id, 'part_index': '0'},
    {'upload_id': upload_id, 'part_index': True},
    {'upload_id': upload_id, 'part_index': -1},
    {'upload_id': upload_id, 'part_index': 0},
  ):
    cleanup_upload_part(part_info)

  assert part.read_bytes() == b'part'
  assert victim.read_bytes() == b'victim'


def test_cleanup_upload_part_removes_part_index_above_old_limit(archive_dir):
  upload_id = str(uuid.uuid4())
  part_index = 10001
  part = archive_dir / f'{upload_id}_{part_index}'
  part.write_bytes(b'part')
  part_stat = os.lstat(part)

  cleanup_upload_part({
    'upload_id': upload_id,
    'part_index': part_index,
    'size': 4,
    'device': part_stat.st_dev,
    'inode': part_stat.st_ino,
  })

  assert not part.exists()


def test_generate_chunks_assembles_more_than_old_limit_in_numeric_order(archive_dir):
  upload_id = str(uuid.uuid4())
  totalparts = 10001
  for index in range(totalparts):
    (archive_dir / f'{upload_id}_{index}').write_bytes(bytes([65 + index % 26]))
  expected = bytes(65 + index % 26 for index in range(totalparts))

  chunks = [chunk.read() for chunk, _total in generate_chunks(upload_id, totalparts)]

  assert b''.join(chunks) == expected
  assert not any(name.startswith(f'{upload_id}_') for name in os.listdir(archive_dir))


def test_cleanup_upload_part_ignores_supplied_path(archive_dir):
  upload_id = str(uuid.uuid4())
  part = archive_dir / f'{upload_id}_0'
  part.write_bytes(b'part')
  part_stat = os.lstat(part)
  victim = archive_dir / 'cleanup-upload-part-victim'
  victim.write_bytes(b'victim')

  cleanup_upload_part({
    'upload_id': upload_id,
    'part_index': 0,
    'size': 4,
    'device': part_stat.st_dev,
    'inode': part_stat.st_ino,
    'path': str(victim),
  })

  assert not part.exists()
  assert victim.read_bytes() == b'victim'


def test_cleanup_upload_part_skips_replaced_part(archive_dir):
  upload_id = str(uuid.uuid4())
  part = archive_dir / f'{upload_id}_0'
  part.write_bytes(b'old')
  old_stat = os.lstat(part)
  part_info = {
    'upload_id': upload_id,
    'part_index': 0,
    'size': 3,
    'device': old_stat.st_dev,
    'inode': old_stat.st_ino,
  }
  replacement = archive_dir / 'replacement'
  replacement.write_bytes(b'new')
  os.replace(replacement, part)

  cleanup_upload_part(part_info)

  assert part.read_bytes() == b'new'


def test_cleanup_upload_part_skips_size_mismatch(archive_dir):
  upload_id = str(uuid.uuid4())
  part = archive_dir / f'{upload_id}_0'
  part.write_bytes(b'hello')
  part_stat = os.lstat(part)

  cleanup_upload_part({
    'upload_id': upload_id,
    'part_index': 0,
    'size': 4,
    'device': part_stat.st_dev,
    'inode': part_stat.st_ino,
  })

  assert part.read_bytes() == b'hello'


def test_cleanup_upload_part_unlinks_symlink_without_touching_target(archive_dir):
  upload_id = str(uuid.uuid4())
  target = archive_dir / 'target'
  target.write_bytes(b'secret')
  link = archive_dir / f'{upload_id}_0'
  try:
    os.symlink(str(target), str(link))
  except (OSError, NotImplementedError):
    pytest.skip('symlinks are unavailable on this platform')
  link_stat = os.lstat(link)

  cleanup_upload_part({
    'upload_id': upload_id,
    'part_index': 0,
    'size': link_stat.st_size,
    'device': link_stat.st_dev,
    'inode': link_stat.st_ino,
  })

  assert target.read_bytes() == b'secret'
  assert not os.path.lexists(str(link))
