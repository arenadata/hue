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

import pytest

from desktop.lib.upload_lifecycle import is_safe_upload_id


@pytest.mark.parametrize(
  'upload_id',
  [
    '1',
    'abc',
    '11111111-2222-3333-4444-555555555555',
    'A' * 64,
  ],
)
def test_safe_upload_ids(upload_id):
  assert is_safe_upload_id(upload_id)


@pytest.mark.parametrize(
  'upload_id',
  [
    '',
    None,
    '../x',
    'a/b',
    'a\\b',
    '.',
    '..',
    'a_b',
    'a.b',
    'abc\n',
    'A' * 65,
  ],
)
def test_unsafe_upload_ids(upload_id):
  assert not is_safe_upload_id(upload_id)
