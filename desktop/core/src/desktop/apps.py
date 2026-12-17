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

from django.apps import AppConfig


class DesktopConfig(AppConfig):
  name = 'desktop'
  verbose_name = 'Hue Desktop'

  def ready(self):
    from desktop.lib.temp_cleanup import is_server_process, log_archive_tempdir_configuration, start_if_server_process

    if is_server_process():
      # Do not create the directory here: preload_app is False, but keeping startup read-only
      # avoids any dependency on where Django's app registry is initialized.
      log_archive_tempdir_configuration()
    start_if_server_process()
