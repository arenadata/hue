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
import uuid
import shutil
import tempfile
import urllib.parse
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.uploadhandler import MemoryFileUploadHandler, TemporaryFileUploadHandler
from django.test import RequestFactory, TestCase
from django.test.client import MULTIPART_CONTENT

from filebrowser.api import rename, upload_chunks as api_upload_chunks, upload_file
from filebrowser.conf import (
  ARCHIVE_UPLOAD_TEMPDIR,
  MAX_FILE_SIZE_UPLOAD_LIMIT,
  RESTRICT_FILE_EXTENSIONS,
)
from filebrowser.utils import UploadPartError
from hadoop.fs.upload import FineUploaderChunkedUploadHandler


def test_upload_chunks_invalid_archive_tempdir_returns_500():
  query = urllib.parse.urlencode(
    {
      'qquuid': str(uuid.uuid4()),
      'qqfilename': 'test.txt',
      'dest': '/tmp',
      'qqtotalfilesize': '5',
      'qqtotalparts': '1',
      'qqpartindex': '0',
      'qqchunksize': '5',
    }
  )
  request = RequestFactory().post(
    '/api/v1/storage/upload/chunks?' + query,
    data={'hdfs_file': SimpleUploadedFile('test.txt', b'hello')},
    content_type=MULTIPART_CONTENT,
  )
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    request.upload_handlers = [
      FineUploaderChunkedUploadHandler(request),
      MemoryFileUploadHandler(request),
      TemporaryFileUploadHandler(request),
    ]
    response = api_upload_chunks(request)
  finally:
    reset()

  assert response.status_code == 500
  assert json.loads(response.content)['success'] is False


class TestSimpleFileUploadAPI:
  def test_file_upload_success(self):
    with patch('filebrowser.api.string_io') as string_io:
      with patch('filebrowser.api.stat_absolute_path') as stat_absolute_path:
        with patch('filebrowser.api._massage_stats') as _massage_stats:
          request = Mock(
            method='POST',
            META=Mock(),
            POST={'destination_path': 's3a://test-bucket/test-user/'},
            FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
            body=Mock(),
            fs=Mock(
              join=Mock(),
              exists=Mock(side_effect=[False, True]),
              isdir=Mock(return_value=False),
              upload_v1=Mock(return_value=None),
              stats=Mock(),
              rmtree=Mock(),
            ),
          )

          _massage_stats.return_value = {
            "path": "s3a://test-bucket/test-user/test_file.txt",
            "size": 12,
            "atime": 1731527617,
            "mtime": 1731527620,
            "mode": 33188,
            "user": "test-user",
            "group": "test-user",
            "blockSize": 134217728,
            "replication": 3,
            "type": "file",
            "rwx": "-rw-r--r--",
          }

          resets = [
            RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
            MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
          ]
          try:
            response = upload_file(request)
            response_data = json.loads(response.content)

            request.fs.rmtree.assert_not_called()
            assert response.status_code == 200
            assert response_data['uploaded_file_stats'] == {
              "path": "s3a://test-bucket/test-user/test_file.txt",
              "size": 12,
              "atime": 1731527617,
              "mtime": 1731527620,
              "mode": 33188,
              "user": "test-user",
              "group": "test-user",
              "blockSize": 134217728,
              "replication": 3,
              "type": "file",
              "rwx": "-rw-r--r--",
            }
          finally:
            for reset in resets:
              reset()

  def test_upload_invalid_file_type(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/'},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(),
          exists=Mock(side_effect=[False, True]),
          isdir=Mock(return_value=False),
          upload_v1=Mock(return_value=None),
          stats=Mock(),
        ),
      )
      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing('.exe,.txt'),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
      ]
      try:
        response = upload_file(request)
        res_content = response.content.decode('utf-8')

        assert response.status_code == 400
        assert res_content == 'Uploading files with type ".txt" is not allowed. Hue is configured to restrict this type.'
      finally:
        for reset in resets:
          reset()

  def test_upload_file_exceeds_max_size(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/'},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(),
          exists=Mock(side_effect=[False, True]),
          isdir=Mock(return_value=False),
          upload_v1=Mock(return_value=None),
          stats=Mock(),
        ),
      )
      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(5),
      ]
      try:
        response = upload_file(request)
        res_content = response.content.decode('utf-8')

        assert response.status_code == 413
        assert res_content == 'File exceeds maximum allowed size of 5 bytes. Hue is configured to restrict uploads larger than this limit.'
      finally:
        for reset in resets:
          reset()

  def test_upload_file_already_exists(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/'},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(return_value='s3a://test-bucket/test-user/test_file.txt'),
          exists=Mock(return_value=True),
          isdir=Mock(return_value=True),
          upload_v1=Mock(return_value=None),
          stats=Mock(),
        ),
      )
      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
      ]
      try:
        response = upload_file(request)

        assert response.status_code == 409
        assert response.content.decode('utf-8') == 'The file test_file.txt already exists at the destination path.'
      finally:
        for reset in resets:
          reset()

  def test_overwrite_existing_file_success(self):
    with patch('filebrowser.api.string_io') as string_io:
      with patch('filebrowser.api.stat_absolute_path') as stat_absolute_path:
        with patch('filebrowser.api._massage_stats') as _massage_stats:
          request = Mock(
            method='POST',
            META=Mock(),
            POST={'destination_path': 's3a://test-bucket/test-user/', 'overwrite': True},
            FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
            body=Mock(),
            fs=Mock(
              join=Mock(return_value='s3a://test-bucket/test-user/test_file.txt'),
              exists=Mock(side_effect=[True, True]),
              isdir=Mock(return_value=False),
              upload_v1=Mock(return_value=None),
              stats=Mock(),
              rmtree=Mock(),
            ),
          )

          _massage_stats.return_value = {
            "path": "s3a://test-bucket/test-user/test_file.txt",
            "size": 12,
            "atime": 1731527617,
            "mtime": 1731527620,
            "mode": 33188,
            "user": "test-user",
            "group": "test-user",
            "blockSize": 134217728,
            "replication": 3,
            "type": "file",
            "rwx": "-rw-r--r--",
          }

          resets = [
            RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
            MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
          ]
          try:
            response = upload_file(request)
            response_data = json.loads(response.content)

            request.fs.rmtree.assert_called_once_with('s3a://test-bucket/test-user/test_file.txt')
            assert response.status_code == 200
            assert response_data['uploaded_file_stats'] == {
              "path": "s3a://test-bucket/test-user/test_file.txt",
              "size": 12,
              "atime": 1731527617,
              "mtime": 1731527620,
              "mode": 33188,
              "user": "test-user",
              "group": "test-user",
              "blockSize": 134217728,
              "replication": 3,
              "type": "file",
              "rwx": "-rw-r--r--",
            }
          finally:
            for reset in resets:
              reset()

  def test_overwrite_existing_file_exception(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/', 'overwrite': True},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(return_value='s3a://test-bucket/test-user/test_file.txt'),
          exists=Mock(side_effect=[True, True]),
          isdir=Mock(return_value=False),
          upload_v1=Mock(return_value=None),
          stats=Mock(),
          rmtree=Mock(side_effect=Exception('Filesystem rmtree exception')),
        ),
      )

      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
      ]
      try:
        response = upload_file(request)

        request.fs.rmtree.assert_called_once_with('s3a://test-bucket/test-user/test_file.txt')
        assert response.status_code == 500
        assert response.content.decode('utf-8') == 'Failed to remove already existing file.'
      finally:
        for reset in resets:
          reset()

  def test_destination_path_does_not_exists(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/'},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(),
          exists=Mock(return_value=False),
          isdir=Mock(return_value=True),
          upload_v1=Mock(return_value=None),
          stats=Mock(),
        ),
      )
      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
      ]
      try:
        response = upload_file(request)

        assert response.status_code == 404
        assert response.content.decode('utf-8') == 'The destination path s3a://test-bucket/test-user/ does not exist.'
      finally:
        for reset in resets:
          reset()

  def test_file_upload_failure(self):
    with patch('filebrowser.api.string_io') as string_io:
      request = Mock(
        method='POST',
        META=Mock(),
        POST={'destination_path': 's3a://test-bucket/test-user/'},
        FILES={'file': SimpleUploadedFile('test_file.txt', b'Hello World!')},
        body=Mock(),
        fs=Mock(
          join=Mock(return_value='s3a://test-bucket/test-user/test_file.txt'),
          exists=Mock(side_effect=[False, True]),
          isdir=Mock(return_value=True),
          upload_v1=Mock(side_effect=Exception('Upload exception occured!')),
          stats=Mock(),
        ),
      )
      resets = [
        RESTRICT_FILE_EXTENSIONS.set_for_testing(''),
        MAX_FILE_SIZE_UPLOAD_LIMIT.set_for_testing(-1),
      ]
      try:
        response = upload_file(request)

        assert response.status_code == 500
        assert response.content.decode('utf-8') == 'Upload to s3a://test-bucket/test-user/test_file.txt failed: Upload exception occured!'
      finally:
        for reset in resets:
          reset()


class TestRenameAPI:
  def test_rename_success(self):
    request = Mock(
      method='POST',
      POST={'source_path': 's3a://test-bucket/test-user/source.txt', 'destination_path': 'new_name.txt'},
      body=Mock(),
      fs=Mock(
        exists=Mock(return_value=False),
        join=Mock(return_value='s3a://test-bucket/test-user/new_name.txt'),
        rename=Mock(),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('')
    try:
      response = rename(request)

      assert response.status_code == 200
      request.fs.rename.assert_called_once_with('s3a://test-bucket/test-user/source.txt', 's3a://test-bucket/test-user/new_name.txt')
    finally:
      reset()

  def test_rename_restricted_file_type(self):
    request = Mock(
      method='POST',
      POST={'source_path': 's3a://test-bucket/test-user/source.txt', 'destination_path': 'new_name.exe'},
      body=Mock(),
      fs=Mock(
        rename=Mock(),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('.exe,.txt')
    try:
      response = rename(request)

      assert response.status_code == 403
      assert response.content.decode('utf-8') == 'Cannot rename file to a restricted file type: ".exe"'
    finally:
      reset()

  def test_rename_hash_in_path(self):
    request = Mock(
      method='POST',
      POST={'source_path': 's3a://test-bucket/test-user/source.txt', 'destination_path': 'new#name.txt'},
      body=Mock(),
      fs=Mock(
        rename=Mock(),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('')
    try:
      response = rename(request)

      assert response.status_code == 400
      assert response.content.decode('utf-8') == 'Hashes are not allowed in file or directory names. Please choose a different name.'
    finally:
      reset()

  def test_rename_destination_exists(self):
    request = Mock(
      method='POST',
      POST={'source_path': 's3a://test-bucket/test-user/source.txt', 'destination_path': 'new_name.txt'},
      body=Mock(),
      fs=Mock(
        rename=Mock(),
        exists=Mock(return_value=True),
        join=Mock(return_value='s3a://test-bucket/test-user/new_name.txt'),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('')
    try:
      response = rename(request)

      assert response.status_code == 409
      assert response.content.decode('utf-8') == 'The destination path s3a://test-bucket/test-user/new_name.txt already exists.'
    finally:
      reset()

  def test_rename_no_source_path(self):
    request = Mock(
      method='POST',
      POST={'destination_path': 'new_name.txt'},
      body=Mock(),
      fs=Mock(
        rename=Mock(),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('')
    try:
      response = rename(request)

      assert response.status_code == 400
      assert response.content.decode('utf-8') == 'Missing required parameters: source_path and destination_path'
    finally:
      reset()

  def test_rename_no_destination_path(self):
    request = Mock(
      method='POST',
      POST={'source_path': 's3a://test-bucket/test-user/source.txt'},
      body=Mock(),
      fs=Mock(
        rename=Mock(),
      ),
    )
    reset = RESTRICT_FILE_EXTENSIONS.set_for_testing('')
    try:
      response = rename(request)

      assert response.status_code == 400
      assert response.content.decode('utf-8') == 'Missing required parameters: source_path and destination_path'
    finally:
      reset()


class TestUploadChunksValidationAPI(TestCase):
  def setup_method(self, method):
    self.archive = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.archive, True)
    reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(self.archive)
    self.addCleanup(reset)

  def _post(self, url, data, content_type=MULTIPART_CONTENT):
    request = RequestFactory().post(url, data=data, content_type=content_type)
    request.user = SimpleNamespace(username='tester')
    request.upload_handlers = [
      FineUploaderChunkedUploadHandler(request),
      MemoryFileUploadHandler(request),
      TemporaryFileUploadHandler(request),
    ]
    return api_upload_chunks(request)

  def _body(self, response):
    return json.loads(response.content.decode('utf-8'))

  def _url(self, **overrides):
    params = {
      'dest': '/tmp',
      'qquuid': '123',
      'qqfilename': 'test.txt',
      'qqtotalfilesize': '5',
      'qqtotalparts': '1',
      'qqpartindex': '0',
      'qqchunksize': '5',
    }
    params.update(overrides)
    params = {key: value for key, value in params.items() if value is not None}
    return '/api/v1/storage/upload/chunks?' + urllib.parse.urlencode(params)

  def test_missing_totalparts_with_chunksize_cleans_stored_part(self):
    url = self._url(qqtotalparts=None, qqchunksize='50', qqtotalfilesize='100')
    with patch('filebrowser.api.perform_upload_task') as perform_upload_task:
      response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'x' * 50)})

    assert response.status_code == 409
    assert self._body(response) == {'success': False, 'error': 'Upload part size mismatch'}
    perform_upload_task.assert_not_called()
    assert not os.path.exists(os.path.join(self.archive, '123_0'))

  def test_validation_failure_after_store_cleans_part(self):
    with patch('filebrowser.api.validate_upload_part', side_effect=UploadPartError('Upload part size mismatch')):
      response = self._post(self._url(), {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 409
    assert self._body(response)['success'] is False
    assert not os.path.exists(os.path.join(self.archive, '123_0'))

  def test_unexpected_validation_error_after_store_cleans_part(self):
    with patch('filebrowser.api.validate_upload_part', side_effect=RuntimeError('boom')):
      response = self._post(self._url(), {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 500
    assert not os.path.exists(os.path.join(self.archive, '123_0'))

  def test_single_chunk_upload_task_value_error_cleans_part(self):
    url = self._url(qqtotalparts=None, qqchunksize=None, qqpartindex=None)
    with patch('filebrowser.api.perform_upload_task', side_effect=ValueError('bad upload')):
      response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 400
    assert not os.path.exists(os.path.join(self.archive, '123_0'))

  def test_single_chunk_upload_task_exception_cleans_part(self):
    url = self._url(qqtotalparts=None, qqchunksize=None, qqpartindex=None)
    with patch('filebrowser.api.perform_upload_task', side_effect=RuntimeError('boom')):
      response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 500
    assert not os.path.exists(os.path.join(self.archive, '123_0'))

  def test_valid_part_returns_200_and_keeps_part(self):
    response = self._post(self._url(), {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 200
    assert self._body(response) == {'uuid': '123'}
    assert os.path.getsize(os.path.join(self.archive, '123_0')) == 5

  def test_valid_multipart_part_returns_200_and_keeps_part(self):
    url = self._url(qqtotalparts='3', qqpartindex='1', qqchunksize='5', qqtotalfilesize='15')
    response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 200
    assert self._body(response) == {'uuid': '123'}
    assert os.path.getsize(os.path.join(self.archive, '123_1')) == 5

  def test_part_above_old_limit_returns_200_and_keeps_part(self):
    url = self._url(qqtotalparts='10001', qqpartindex='10000', qqchunksize='5', qqtotalfilesize='50005')
    response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 200
    assert self._body(response) == {'uuid': '123'}
    assert os.path.getsize(os.path.join(self.archive, '123_10000')) == 5

  def test_invalid_totalparts_returns_400(self):
    for totalparts in ('0', '-1'):
      response = self._post(self._url(qqtotalparts=totalparts), {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

      assert response.status_code == 400
      assert os.listdir(self.archive) == []

  def test_explicit_single_part_with_zero_chunksize_returns_200_and_keeps_part(self):
    url = self._url(qqtotalparts='1', qqchunksize='0', qqtotalfilesize='5')
    response = self._post(url, {'hdfs_file': SimpleUploadedFile('test.txt', b'hello')})

    assert response.status_code == 200
    assert self._body(response) == {'uuid': '123'}
    assert os.path.getsize(os.path.join(self.archive, '123_0')) == 5

  def test_early_error_cleans_prestored_part(self):
    part_path = os.path.join(self.archive, '123_0')
    with open(part_path, 'wb') as output:
      output.write(b'hello')
    part_stat = os.lstat(part_path)
    request = RequestFactory().post(self._url(), data='{}', content_type='application/json')
    request.META['chunk_upload_part'] = {
      'upload_id': '123',
      'part_index': 0,
      'size': 5,
      'device': part_stat.st_dev,
      'inode': part_stat.st_ino,
      'path': part_path,
    }

    response = api_upload_chunks(request)

    assert response.status_code == 400
    assert not os.path.exists(part_path)
