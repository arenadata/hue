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
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.uploadhandler import MemoryFileUploadHandler, StopUpload, TemporaryFileUploadHandler
from django.test import RequestFactory

from desktop.lib import upload_lifecycle
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR
from hadoop.fs.upload import FineUploaderChunkedUploadHandler, HDFSfileUploadHandler


@pytest.fixture
def archive_dir(tmp_path):
  directory = tmp_path / 'archive'
  directory.mkdir()
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(directory))
  try:
    yield directory
  finally:
    reset()


def _request(**params):
  return RequestFactory().get('/filebrowser/upload/chunks/file', params)


def _chunk_request(**overrides):
  params = {
    'qquuid': '11111111-2222-3333-4444-555555555555',
    'qqpartindex': '0',
    'qqpartbyteoffset': '0',
    'qqtotalfilesize': '5',
    'qqtotalparts': '1',
    'qqfilename': 'data.csv',
    'qqchunksize': '5',
    'dest': '/tmp',
  }
  params.update(overrides)
  request = _request(**params)
  request.user = SimpleNamespace(username='tester')
  return request


def test_invalid_archive_tempdir_stops_chunk_upload():
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    handler = FineUploaderChunkedUploadHandler(_chunk_request())
  finally:
    reset()

  assert handler._is_chunk_upload is False
  assert handler._invalid_archive_tempdir is True
  assert handler.chunk_file_path is None

  with pytest.raises(StopUpload):
    handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  with pytest.raises(StopUpload):
    handler.receive_data_chunk(b'hello', 0)

  assert not os.path.exists(os.path.join(os.getcwd(), '11111111-2222-3333-4444-555555555555_0'))


def test_missing_archive_tempdir_is_created_for_chunk_upload(tmp_path):
  missing = tmp_path / 'missing'
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(missing))
  try:
    handler = FineUploaderChunkedUploadHandler(_chunk_request())
    handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
    assert handler.receive_data_chunk(b'hello', 0) is None
    handler.file_complete(5)
  finally:
    reset()

  part = missing / '11111111-2222-3333-4444-555555555555_0'
  assert part.read_bytes() == b'hello'


def test_chunk_upload_creates_an_active_marker(archive_dir):
  request = _chunk_request()
  request.user = SimpleNamespace(username='alice')
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  handler.receive_data_chunk(b'hello', 0)
  handler.file_complete(5)

  marker = upload_lifecycle.read_marker(str(archive_dir), '11111111-2222-3333-4444-555555555555')

  assert marker['state'] == upload_lifecycle.STATE_ACTIVE
  assert marker['user'] == 'alice'
  assert marker['expected_parts'] == 1
  assert marker['expected_size'] == 5


def test_chunk_part_refreshes_the_marker(archive_dir, monkeypatch):
  clock = [1000.0]
  monkeypatch.setattr(upload_lifecycle.time, 'time', lambda: clock[0])
  request = _chunk_request()
  request.user = SimpleNamespace(username='alice')
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  clock[0] = 1001.0
  handler._marker_refreshed = False
  handler.receive_data_chunk(b'hello', 0)

  marker = upload_lifecycle.read_marker(str(archive_dir), '11111111-2222-3333-4444-555555555555')

  assert marker['created_at'] == 1000.0
  assert marker['updated_at'] == 1001.0


def test_chunk_handler_releases_the_upload_lock(archive_dir):
  request = _chunk_request()
  request.user = SimpleNamespace(username='tester')
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  handler.receive_data_chunk(b'hello', 0)
  handler.file_complete(5)

  lock = upload_lifecycle.upload_lock(
    str(archive_dir), '11111111-2222-3333-4444-555555555555', blocking=False
  )
  lock.acquire()
  lock.release()


def test_foreign_owner_stops_a_chunk_part(archive_dir):
  upload_lifecycle.write_marker(
    str(archive_dir), '11111111-2222-3333-4444-555555555555', 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice'
  )
  request = _chunk_request()
  request.user = SimpleNamespace(username='bob')
  handler = FineUploaderChunkedUploadHandler(request)

  with pytest.raises(StopUpload):
    handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)


def test_terminal_marker_stops_a_chunk_part(archive_dir):
  upload_id = '11111111-2222-3333-4444-555555555555'
  upload_lifecycle.write_marker(
    str(archive_dir), upload_id, 1, 5, upload_lifecycle.STATE_ACTIVE, 'alice'
  )
  upload_lifecycle.mark_completed(str(archive_dir), upload_id, 'alice')
  request = _chunk_request()
  request.user = SimpleNamespace(username='alice')
  handler = FineUploaderChunkedUploadHandler(request)

  with pytest.raises(StopUpload):
    handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)


def test_non_chunk_upload_returns_raw_data_and_creates_no_zero_part(archive_dir):
  request = _request()
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('file', 'data.csv', 'text/csv', 5)

  assert handler.chunk_file_path is None
  assert handler.receive_data_chunk(b'hello', 0) == b'hello'
  assert handler.file_complete(5) is None
  assert not (archive_dir / '_0').exists()
  assert list(archive_dir.iterdir()) == []


@pytest.mark.parametrize('unsafe_uuid', ['../x', 'a/b', 'a_b', 'a.b', '', 'A' * 65])
def test_unsafe_upload_id_does_not_create_a_part(archive_dir, unsafe_uuid):
  request = _chunk_request(qquuid=unsafe_uuid)
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler.chunk_file_path is None
  assert handler.receive_data_chunk(b'hello', 0) == b'hello'
  assert handler.file_complete(5) is None
  assert list(archive_dir.iterdir()) == []


def test_chunk_endpoint_allowlist_rejects_extra_path_suffix(archive_dir):
  request = RequestFactory().get(
    '/filebrowser/upload/chunks-extra',
    {
      'qquuid': '11111111-2222-3333-4444-555555555555',
      'qqpartindex': '0',
      'qqtotalfilesize': '5',
      'qqtotalparts': '1',
      'qqchunksize': '5',
      'qqfilename': 'data.csv',
      'dest': '/tmp',
    },
  )
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler._is_chunk_upload is False
  assert handler.receive_data_chunk(b'hello', 0) == b'hello'
  assert list(archive_dir.iterdir()) == []


def test_chunk_endpoint_allowlist_accepts_public_api_path(archive_dir):
  request = RequestFactory().get(
    '/api/v1/storage/upload/chunks',
    {
      'qquuid': '11111111-2222-3333-4444-555555555555',
      'qqpartindex': '0',
      'qqtotalfilesize': '5',
      'qqtotalparts': '1',
      'qqchunksize': '5',
      'qqfilename': 'data.csv',
      'dest': '/tmp',
    },
  )
  request.user = SimpleNamespace(username='tester')
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  handler.receive_data_chunk(b'hello', 0)
  handler.file_complete(5)

  assert handler._is_chunk_upload is True
  assert (archive_dir / '11111111-2222-3333-4444-555555555555_0').read_bytes() == b'hello'


def test_qquuid_on_a_classic_endpoint_is_not_a_chunk_request(archive_dir):
  request = RequestFactory().get(
    '/filebrowser/upload/file',
    {
      'qquuid': '11111111-2222-3333-4444-555555555555',
      'qqpartindex': '0',
    },
  )
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler.chunk_file_path is None
  assert handler.receive_data_chunk(b'hello', 0) == b'hello'
  assert list(archive_dir.iterdir()) == []


def test_safe_chunk_request_consumes_data_and_writes_the_part(archive_dir):
  request = _chunk_request()
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler.receive_data_chunk(b'hello', 0) is None
  assert handler.file_complete(5) is None
  assert (archive_dir / '11111111-2222-3333-4444-555555555555_0').read_bytes() == b'hello'


def test_chunk_above_old_limit_writes_the_part(archive_dir):
  request = _chunk_request(
    qqtotalparts='10001',
    qqpartindex='10000',
    qqchunksize='5',
    qqtotalfilesize='50005',
  )
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler.receive_data_chunk(b'hello', 0) is None
  assert handler.file_complete(5) is None
  assert (archive_dir / '11111111-2222-3333-4444-555555555555_10000').read_bytes() == b'hello'


def test_repeated_part_request_truncates_instead_of_appending(archive_dir):
  part_path = archive_dir / '11111111-2222-3333-4444-555555555555_0'

  first = FineUploaderChunkedUploadHandler(_chunk_request())
  first.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  first.receive_data_chunk(b'hello', 0)
  first.file_complete(5)

  second = FineUploaderChunkedUploadHandler(_chunk_request())
  second.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  second.receive_data_chunk(b'world', 0)
  second.file_complete(5)

  assert part_path.read_bytes() == b'world'
  assert oct(part_path.stat().st_mode & 0o777) == '0o600'


def test_hdfs_handler_does_not_touch_the_filesystem_for_non_hdfs_fields(archive_dir, monkeypatch):
  def fail_get_filesystem(*args, **kwargs):
    raise AssertionError('HDFS handler must be lazy for unrelated multipart requests')

  monkeypatch.setattr('hadoop.fs.upload.fsmanager.get_filesystem', fail_get_filesystem)
  request = RequestFactory().get('/indexer/api/indexer/upload_local_file/')
  handler = HDFSfileUploadHandler(request)

  handler.new_file('file', 'data.csv', 'text/csv', 5)

  assert handler._activated is False


def test_hdfs_handler_does_not_claim_non_hdfs_destinations(archive_dir, monkeypatch):
  def fail_get_filesystem(*args, **kwargs):
    raise AssertionError('HDFS handler must not claim an S3 destination')

  monkeypatch.setattr('hadoop.fs.upload.fsmanager.get_filesystem', fail_get_filesystem)
  request = RequestFactory().get('/filebrowser/upload/file', {'dest': 's3a://bucket/user'})
  handler = HDFSfileUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler._activated is False
  assert handler.receive_data_chunk(b'hello', 0) == b'hello'


def test_empty_single_part_is_stored(archive_dir):
  request = _chunk_request(qqtotalfilesize='0', qqchunksize='0')
  handler = FineUploaderChunkedUploadHandler(request)

  handler.new_file('hdfs_file', 'empty.csv', 'text/csv', 0)
  handler.file_complete(0)

  part_path = archive_dir / '11111111-2222-3333-4444-555555555555_0'
  assert part_path.exists()
  assert part_path.stat().st_size == 0
  part_stat = os.lstat(part_path)
  assert request.META['chunk_upload_part']['size'] == 0
  assert request.META['chunk_upload_part']['device'] == part_stat.st_dev
  assert request.META['chunk_upload_part']['inode'] == part_stat.st_ino


def test_hdfs_handler_skips_extra_chunk_paths(archive_dir, monkeypatch):
  def fail_get_filesystem(*args, **kwargs):
    raise AssertionError('HDFS handler must not claim a chunk-like path')

  monkeypatch.setattr('hadoop.fs.upload.fsmanager.get_filesystem', fail_get_filesystem)
  request = RequestFactory().get(
    '/filebrowser/upload/chunks-extra',
    {'qquuid': '11111111-2222-3333-4444-555555555555', 'dest': '/tmp'},
  )
  handler = HDFSfileUploadHandler(request)

  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)

  assert handler._activated is False


def test_hdfs_handler_skips_chunk_requests(archive_dir, monkeypatch):
  def fail_get_filesystem(*args, **kwargs):
    raise AssertionError('HDFS handler must not initialize for chunk requests')

  monkeypatch.setattr('hadoop.fs.upload.fsmanager.get_filesystem', fail_get_filesystem)
  request = _chunk_request()
  handler = HDFSfileUploadHandler(request)

  assert handler._file is None
  handler.new_file('hdfs_file', 'data.csv', 'text/csv', 5)
  assert handler._activated is False


def test_multipart_handler_chain_delivers_real_bytes(archive_dir):
  request = RequestFactory().post(
    '/indexer/api/indexer/upload_local_file/',
    {'file': SimpleUploadedFile('data.csv', b'id,name\n1,alpha\n', content_type='text/csv')},
  )
  request.upload_handlers = [
    FineUploaderChunkedUploadHandler(request),
    MemoryFileUploadHandler(request),
    TemporaryFileUploadHandler(request),
  ]

  uploaded = request.FILES['file']

  assert uploaded.size == 16
  assert uploaded.read() == b'id,name\n1,alpha\n'
  assert not (archive_dir / '_0').exists()


def test_filebrowser_generic_file_field_is_not_dropped(archive_dir):
  request = RequestFactory().post(
    '/filebrowser/upload/file',
    {'file': SimpleUploadedFile('data.csv', b'id,name\n1,alpha\n', content_type='text/csv')},
  )
  request.upload_handlers = [
    FineUploaderChunkedUploadHandler(request),
    HDFSfileUploadHandler(request),
    MemoryFileUploadHandler(request),
    TemporaryFileUploadHandler(request),
  ]

  uploaded = request.FILES['file']

  assert uploaded.read() == b'id,name\n1,alpha\n'
  assert not (archive_dir / '_0').exists()


def test_multipart_handler_chain_writes_chunk_and_keeps_files_empty(archive_dir):
  request = RequestFactory().post(
    '/filebrowser/upload/chunks/file?qquuid=11111111-2222-3333-4444-555555555555&qqpartindex=0'
    '&qqfilename=data.csv&dest=/tmp&qqtotalfilesize=10&qqtotalparts=1&qqchunksize=10',
    {'hdfs_file': SimpleUploadedFile('data.csv', b'chunk-body', content_type='text/csv')},
  )
  request.user = SimpleNamespace(username='tester')
  request.upload_handlers = [
    FineUploaderChunkedUploadHandler(request),
    MemoryFileUploadHandler(request),
    TemporaryFileUploadHandler(request),
  ]

  for _ in request.FILES.values():
    pass

  assert (archive_dir / '11111111-2222-3333-4444-555555555555_0').read_bytes() == b'chunk-body'
  assert not (archive_dir / '_0').exists()
