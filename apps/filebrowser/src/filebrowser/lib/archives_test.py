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
import zipfile
import unittest
from io import BytesIO

import pytest
from django.test import TestCase

from desktop.lib.exceptions_renderable import PopupException
from desktop.lib.temp_paths import ARCHIVE_TEMP_PREFIX
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR
from filebrowser.lib.archives import IllegalPathException

from . import archives


class ArchiveTest(TestCase):

  def assert_archive_tempdir(self, directory):
    assert os.path.basename(directory).startswith(ARCHIVE_TEMP_PREFIX)

  def test_zip_file_like(self):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive_file:
      archive_file.writestr('test.txt', 'test')
    buffer.seek(0)

    directory = archives.archive_factory(buffer, 'zip').extract()
    self.assert_archive_tempdir(directory)

    assert os.path.isfile(directory + '/test.txt')
    assert os.path.getsize(directory + '/test.txt') == 4

  def test_zip(self):
    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test.zip')

    # Extract the file
    # This file should only have 'test.txt' in it
    directory = archives.archive_factory(FILE, 'zip').extract()
    assert os.path.exists(directory)
    assert os.path.isdir(directory)
    assert os.path.isfile(directory + '/test.txt')
    assert os.path.getsize(directory + '/test.txt') == 4

    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test5.zip')

    # Extract the file
    # This file should only have 'test.txt' in it
    directory = archives.archive_factory(FILE, 'zip').extract()
    assert os.path.exists(directory)
    assert os.path.isdir(directory)
    assert os.path.isfile(directory + '/tmp/temp/test.txt')
    assert os.path.getsize(directory + '/tmp/temp/test.txt') == 5

  def test_tgz(self):
    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test.tar.gz')

    # Extract the file
    # This file should only have 'test.txt' in it
    directory = archives.archive_factory(FILE, 'tgz').extract()
    self.assert_archive_tempdir(directory)
    assert os.path.exists(directory)
    assert os.path.isdir(directory)
    assert os.path.isfile(directory + '/test.txt')
    assert os.path.getsize(directory + '/test.txt') == 4

    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test2.tar.gz')

    # Extract the file
    # This file should only have 'test.txt' in it
    directory = archives.archive_factory(FILE, 'tar.gz').extract()
    assert os.path.exists(directory)
    assert os.path.isdir(directory)
    assert os.path.isfile(directory + '/home/docs/test.txt')
    assert os.path.getsize(directory + '/home/docs/test.txt') == 4

    # This file should not be extracted as it contains illegal path '../../../Desktop/test.txt'
    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test3.tar.gz')

    factory = archives.archive_factory(FILE, 'tar.gz')
    with pytest.raises(IllegalPathException):
      factory.extract()

    # This file should not be extracted as it contains absolute path
    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test4.tar.gz')

    factory = archives.archive_factory(FILE, 'tar.gz')
    with pytest.raises(IllegalPathException):
      factory.extract()

  def test_bz2(self):
    FILE = os.path.realpath('apps/filebrowser/src/filebrowser/test_data/test.txt.bz2')

    directory = archives.archive_factory(FILE, 'bz2').extract()
    self.assert_archive_tempdir(directory)

    assert os.path.isfile(directory + '/test.txt')
    assert os.path.getsize(directory + '/test.txt') == 4


def _zip_buffer():
  buffer = BytesIO()
  with zipfile.ZipFile(buffer, 'w') as archive_file:
    archive_file.writestr('test.txt', 'test')
  buffer.seek(0)
  return buffer


def test_invalid_archive_tempdir_does_not_fall_back_to_system_temp():
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing('relative/archive')
  try:
    with pytest.raises(PopupException, match='archive_upload_tempdir'):
      archives.archive_factory(_zip_buffer(), 'zip').extract()
  finally:
    reset()


def test_missing_archive_tempdir_is_created_for_extraction(tmp_path):
  missing = tmp_path / 'missing'
  reset = ARCHIVE_UPLOAD_TEMPDIR.set_for_testing(str(missing))
  try:
    directory = archives.archive_factory(_zip_buffer(), 'zip').extract()
  finally:
    reset()

  assert os.path.dirname(directory) == os.path.realpath(str(missing))
  assert os.path.isfile(os.path.join(directory, 'test.txt'))


if __name__ == "__main__":
  unittest.main()
