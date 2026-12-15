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

from desktop.lib.upload_lifecycle import MAX_UPLOAD_PARTS
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR
from filebrowser.utils import (
  UploadPartError,
  calculate_total_size,
  cleanup_upload_chunks,
  generate_chunks,
  get_upload_part_paths,
  get_upload_part_size,
  validate_chunk_destination,
  validate_chunk_filename,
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


@pytest.mark.parametrize('totalparts', [0, -1, MAX_UPLOAD_PARTS + 1])
def test_get_upload_part_paths_rejects_invalid_part_counts(totalparts):
  with pytest.raises(ValueError):
    get_upload_part_paths(str(uuid.uuid4()), totalparts)


def test_calculate_total_size_rejects_unsafe_upload_id():
  with pytest.raises(ValueError):
    calculate_total_size('../x', 1)


def test_cleanup_upload_chunks_ignores_unsafe_upload_id():
  cleanup_upload_chunks('../x', 1)
  cleanup_upload_chunks(str(uuid.uuid4()), MAX_UPLOAD_PARTS + 1)


@pytest.fixture
def archive_dir(tmp_path):
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(tmp_path))
  try:
    yield tmp_path
  finally:
    reset()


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
