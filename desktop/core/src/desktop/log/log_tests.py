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

import logging
import sys

import pytest

import desktop.log

CONF_WITH_CONSOLE_HANDLER = """
[loggers]
keys=root

[handlers]
keys=console

[formatters]
keys=default

[logger_root]
handlers=console

[handler_console]
class=StreamHandler
formatter=default
level=INFO
args=(sys.stderr,)

[formatter_default]
format=%(message)s
"""


@pytest.fixture(autouse=True)
def restore_root_logger(monkeypatch):
  """Preserve the process logging setup across each test."""
  root = logging.getLogger()
  saved_handlers = root.handlers[:]
  saved_level = root.level
  saved_log_dir = desktop.log._log_dir
  saved_disabled = {}
  for name, logger in list(root.manager.loggerDict.items()):
    if isinstance(logger, logging.Logger):
      saved_disabled[name] = logger.disabled
  db_logger = logging.getLogger('django.db.backends')  # basic_logging touches this entry
  saved_db_level = db_logger.level
  monkeypatch.setattr(desktop.log, 'FORCE_DEBUG', False)
  yield
  current_handlers = root.handlers[:]
  root.handlers[:] = saved_handlers
  root.setLevel(saved_level)
  desktop.log._log_dir = saved_log_dir
  db_logger.setLevel(saved_db_level)
  for handler in current_handlers:
    if handler not in saved_handlers:
      handler.close()
  for name, logger in list(root.manager.loggerDict.items()):
    if isinstance(logger, logging.Logger):
      logger.disabled = saved_disabled.get(name, False)


def _console_stream_handler():
  """Return the stdout/stderr StreamHandler attached to the root logger, if any."""
  for handler in logging.getLogger().handlers:
    if isinstance(handler, logging.StreamHandler) and handler.stream in (sys.stderr, sys.stdout):
      return handler
  return None


@pytest.mark.parametrize(
  ('loglevel', 'debug', 'expected'),
  [
    ('DEBUG', None, logging.DEBUG),
    (None, None, logging.INFO),
    (None, '1', logging.DEBUG),
  ],
)
def test_basic_logging_env_levels_the_console_handler(
  monkeypatch, tmp_path, loglevel, debug, expected
):
  """basic_logging() levels the console handler from the env, the root logger stays DEBUG."""
  log_conf = tmp_path / 'log.conf'
  log_conf.write_text(CONF_WITH_CONSOLE_HANDLER)
  monkeypatch.setenv('DESKTOP_LOG_CONF_FILE', str(log_conf))
  monkeypatch.delenv('DESKTOP_LOGLEVEL', raising=False)
  monkeypatch.delenv('DESKTOP_DEBUG', raising=False)
  if loglevel:
    monkeypatch.setenv('DESKTOP_LOGLEVEL', loglevel)
  if debug:
    monkeypatch.setenv('DESKTOP_DEBUG', debug)

  desktop.log.basic_logging('basic_logging_tests', log_dir=str(tmp_path))

  assert _console_stream_handler().level == expected
  assert logging.getLogger().level == logging.DEBUG
