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

import re

# FineUploader upload IDs are UUID-like strings. The same character set is used by
# the chunk cleanup pattern in desktop.lib.temp_cleanup.
UPLOAD_ID_PATTERN = re.compile(r'\A[A-Za-z0-9-]{1,64}\Z')
MAX_UPLOAD_PARTS = 10000


def is_safe_upload_id(upload_id):
  return isinstance(upload_id, str) and UPLOAD_ID_PATTERN.fullmatch(upload_id) is not None
