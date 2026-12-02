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

from contextlib import ExitStack
from unittest.mock import Mock, patch

import optparse
import logging
import signal
import tempfile

import pytest

import desktop.lib.paths
import desktop.supervisor


def _make_options(daemonize=False):
  return optparse.Values({
    'daemonize': daemonize,
    'pid_file': 'supervisor.pid',
    'log_dir': 'logs',
    'supervisee_exclusions': [],
    'show_supervisees': False,
    'user': 'hue',
    'group': 'hue',
  })


def _main_stack(options, wait_loop_side_effect=None):
  """Patch out everything main() touches outside the logic under test."""
  stack = ExitStack()
  tmp_root = stack.enter_context(tempfile.TemporaryDirectory())
  stack.enter_context(patch.object(desktop.lib.paths, 'get_run_root', return_value=tmp_root))
  stack.enter_context(patch.object(desktop.supervisor, 'parse_args', return_value=options))
  stack.enter_context(patch.object(desktop.supervisor, '_init_log', return_value=None))
  stack.enter_context(patch.object(desktop.supervisor, 'get_supervisees', return_value={}))
  wait_loop = stack.enter_context(patch.object(desktop.supervisor, 'wait_loop'))
  if wait_loop_side_effect is not None:
    wait_loop.side_effect = wait_loop_side_effect
  return stack


@pytest.fixture(autouse=True)
def _supervisor_globals():
  """Keep the module singletons and signal dispositions as the tests found them."""
  old_should_stop = desktop.supervisor.SHOULD_STOP
  old_child_pids = list(desktop.supervisor.CHILD_PIDS)
  old_term = signal.getsignal(signal.SIGTERM)
  old_int = signal.getsignal(signal.SIGINT)
  yield
  desktop.supervisor.SHOULD_STOP = old_should_stop
  desktop.supervisor.CHILD_PIDS[:] = old_child_pids
  signal.signal(signal.SIGTERM, old_term)
  signal.signal(signal.SIGINT, old_int)


def test_sig_handler_raises_stop_requested():
  """sig_handler raises _StopRequested, still a SystemExit, with the signal number in the message."""
  with pytest.raises(SystemExit) as excinfo:
    desktop.supervisor.sig_handler(signal.SIGTERM, None)
  assert isinstance(excinfo.value, desktop.supervisor._StopRequested)
  assert '15' in str(excinfo.value)


def test_main_registers_sigterm_only_in_foreground():
  """The foreground branch registers SIGTERM on sig_handler; daemon mode does not, python-daemon keeps its signal map."""
  registered = []
  real_signal = signal.signal

  def spy(signum, handler):
    if signum == signal.SIGTERM:
      registered.append(handler)
    return real_signal(signum, handler)

  with ExitStack() as stack:
    stack.enter_context(patch.object(desktop.supervisor.signal, 'signal', side_effect=spy))
    stack.enter_context(_main_stack(_make_options()))
    desktop.supervisor.main()
  assert registered == [desktop.supervisor.sig_handler]

  registered[:] = []
  with ExitStack() as stack:
    stack.enter_context(patch.object(desktop.supervisor.signal, 'signal', side_effect=spy))
    stack.enter_context(patch.object(desktop.supervisor.daemon, 'DaemonContext'))
    stack.enter_context(_main_stack(_make_options(daemonize=True)))
    desktop.supervisor.main()
  assert registered == []


def test_daemon_mode_keeps_the_signal_map():
  """Daemon mode wires SIGTERM to sig_handler through DaemonContext.signal_map."""
  with ExitStack() as stack:
    daemon_context = stack.enter_context(patch.object(desktop.supervisor.daemon, 'DaemonContext'))
    stack.enter_context(_main_stack(_make_options(daemonize=True)))
    desktop.supervisor.main()
  assert daemon_context.return_value.signal_map == {signal.SIGTERM: desktop.supervisor.sig_handler}


@pytest.mark.parametrize("stop", [
  desktop.supervisor._StopRequested("Signal 15 received. Exiting"),
  KeyboardInterrupt(),
])
def test_main_exits_0_on_signal_shaped_stop(stop):
  """A signal-shaped stop, _StopRequested or KeyboardInterrupt, makes main() shut the children down and exit 0."""
  desktop.supervisor.SHOULD_STOP = False
  with _main_stack(_make_options(), wait_loop_side_effect=stop):
    with pytest.raises(SystemExit) as excinfo:
      desktop.supervisor.main()
  assert excinfo.value.code == 0
  assert desktop.supervisor.SHOULD_STOP is True


def test_main_exits_1_on_wait_loop_give_up_without_double_shutdown(caplog):
  """The give-up SystemExit raised by shutdown() out of wait_loop passes through main()'s clauses: exit 1, one shutdown, no "Stop requested by signal" log."""
  shutdown_calls = []
  real_shutdown = desktop.supervisor.shutdown

  def counting_shutdown(sups, exit_code=1):
    shutdown_calls.append(exit_code)
    real_shutdown(sups, exit_code=exit_code)

  def give_up(sups, options):
    # The real give-up shape: wait_loop calls shutdown(), whose SystemExit must
    # reach the process as exit 1 through main()'s except clauses, running
    # shutdown exactly once.
    sup = Mock()
    sup.is_alive.return_value = False
    sups.append(sup)
    desktop.supervisor.shutdown(sups)

  caplog.set_level(logging.INFO)
  with patch.object(desktop.supervisor, 'shutdown', side_effect=counting_shutdown):
    with _main_stack(_make_options(), wait_loop_side_effect=give_up):
      with pytest.raises(SystemExit) as excinfo:
        desktop.supervisor.main()
  assert excinfo.value.code == 1
  assert shutdown_calls == [1]
  assert not any(m == "Stop requested by signal" for m in caplog.messages)
  assert sum(1 for m in caplog.messages if m == "Supervisor shutting down!") == 1


def test_main_exits_1_on_foreign_system_exit_after_one_shutdown():
  """A foreign SystemExit is not a requested stop: main() runs one clean shutdown and exits 1, dropping the foreign code."""
  shutdown_calls = []
  real_shutdown = desktop.supervisor.shutdown

  def counting_shutdown(sups, exit_code=1):
    shutdown_calls.append(exit_code)
    real_shutdown(sups, exit_code=exit_code)

  with patch.object(desktop.supervisor, 'shutdown', side_effect=counting_shutdown):
    with _main_stack(_make_options(), wait_loop_side_effect=SystemExit(2)):
      with pytest.raises(SystemExit) as excinfo:
        desktop.supervisor.main()
  # A foreign SystemExit is not a requested stop: shutdown() runs once and the
  # process exits 1, dropping the foreign code.
  assert excinfo.value.code == 1
  assert shutdown_calls == [1]


def test_main_exits_1_on_unexpected_exception():
  """An unexpected exception in the main loop makes main() shut down and exit 1."""
  with _main_stack(_make_options(), wait_loop_side_effect=RuntimeError('boom')):
    with pytest.raises(SystemExit) as excinfo:
      desktop.supervisor.main()
  assert excinfo.value.code == 1


@pytest.mark.parametrize("exit_code", [0, 1])
def test_shutdown_ignores_signals_and_exits_with_given_code(exit_code):
  """shutdown() sets SHOULD_STOP, sends the graceful SIGINT to the children, ignores further signals and exits with the given code."""
  desktop.supervisor.SHOULD_STOP = False
  sup = Mock()
  sup.is_alive.return_value = False
  with patch.object(desktop.supervisor, 'CHILD_PIDS', [4242]):
    with patch.object(desktop.supervisor.os, 'kill') as kill:
      with pytest.raises(SystemExit) as excinfo:
        desktop.supervisor.shutdown([sup], exit_code=exit_code)
  assert excinfo.value.code == exit_code
  assert desktop.supervisor.SHOULD_STOP is True
  assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
  assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
  # The children get the graceful SIGINT; the sup above reports not alive, so
  # the SIGKILL escalation never runs.
  kill.assert_called_once_with(4242, signal.SIGINT)
