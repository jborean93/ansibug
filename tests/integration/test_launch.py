# Copyright (c) 2023 Jordan Borean
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import annotations

import os
import pathlib
import signal
import threading
import time

import pytest
from dap_client import AnsibleProcess, DAPClient, DAPErrorResponse

import ansibug.dap as dap


def test_launch_no_playbook(
    dap_client: DAPClient,
) -> None:
    with pytest.raises(DAPErrorResponse, match="Expected playbook to be specified for launch"):
        dap_client.send(dap.LaunchRequest(arguments={}), dap.LaunchResponse)


def test_launch_invalid_console(
    dap_client: DAPClient,
) -> None:
    launch_args = {"playbook": "main.yml", "console": "invalid"}

    expected = "Unknown console value 'invalid' - expected integratedTerminal or externalTerminal"
    with pytest.raises(DAPErrorResponse, match=expected):
        dap_client.send(dap.LaunchRequest(arguments=launch_args), dap.LaunchResponse)


def test_launch_with_logging(
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
) -> None:
    dap_log_file = tmp_path / f"ansibug-{request.node.name}-dap.log"
    debuggee_log_file = tmp_path / f"ansibug-{request.node.name}-debuggee.log"

    with DAPClient(request.node.name, log_dir=tmp_path) as client:
        client.initialize()

        playbook = tmp_path / "main.yml"
        playbook.write_text(
            r"""
- hosts: localhost
  gather_facts: false
  tasks:
  - name: ping test
    ping:
"""
        )

        proc = client.launch(playbook, playbook_dir=tmp_path)

        client.configuration_done()
        client.wait_for_end(proc)

        assert dap_log_file.exists()
        assert debuggee_log_file.exists()


def test_launch_with_timeout(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    expected = "The client did not start the ansible-playbook process within 0.1 seconds"
    with pytest.raises(DAPErrorResponse, match=expected):
        dap_client.launch(
            ping_playbook,
            playbook_dir=tmp_path,
            launch_options={
                "connectTimeout": 0.1,
            },
            do_not_launch=True,
        )


def test_launch_with_invalid_playbook(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: localhost
gather_facts: false
"""
    )

    # The debuggee connects before the playbook is parsed, it ends the session
    # without an InitializedEvent when the parse fails.
    proc = dap_client.launch(
        playbook,
        playbook_dir=tmp_path,
        wait_for_initialized=False,
    )
    dap_client.wait_for_message(dap.TerminatedEvent)

    _, stderr = proc.communicate()
    assert proc.returncode != 0
    assert b"gather_facts: false" in stderr, stderr


def test_launch_process_ends_before_connect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: localhost
  gather_facts: false
  tasks: []
"""
    )

    # The log file is set up before the debuggee connects, a missing parent
    # dir makes it exit before it connects back.
    proc = dap_client.launch(
        playbook,
        playbook_dir=tmp_path,
        launch_options={"logFile": str(tmp_path / "missing" / "debuggee.log")},
        expected_terminated=True,
    )
    proc.communicate()
    assert proc.returncode != 0

    dap_client.send(dap.DisconnectRequest(), dap.DisconnectResponse)

    # The DA server should exit cleanly without a further ErrorResponse.
    assert dap_client._incoming_msg.get(timeout=10) is None
    assert dap_client._dap_proc.wait() == 0


def test_launch_failure_after_connect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: '{{ undefined_var }}'
  gather_facts: false
  tasks: []
"""
    )

    # Fails after the debuggee connected and the playbook was loaded but
    # before any play runs, so it doesn't wait for configurationDone.
    proc = dap_client.launch(playbook, playbook_dir=tmp_path)
    dap_client.wait_for_message(dap.TerminatedEvent)

    proc.communicate(timeout=30)
    assert proc.returncode != 0


def test_launch_with_disconnect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: localhost
  gather_facts: false
  tasks:
  - name: ping 1
    ping:

  - name: ping 2
    ping:

  - name: ping 3
    ping:
"""
    )

    proc = dap_client.launch(playbook, playbook_dir=tmp_path)

    dap_client.set_breakpoints(playbook, 8)

    dap_client.configuration_done()

    dap_client.wait_for_message(dap.StoppedEvent)
    dap_client.send(dap.DisconnectRequest(terminate_debuggee=False), dap.DisconnectResponse)

    play_out = proc.wait_rc()

    assert "ok=3" in play_out[0]


def test_launch_with_terminate(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: localhost
  gather_facts: false
  tasks:
  - name: ping 1
    ping:

  - name: ping 2
    ping:

  - name: ping 3
    ping:
"""
    )

    proc = dap_client.launch(playbook, playbook_dir=tmp_path)

    dap_client.set_breakpoints(playbook, 8)

    dap_client.configuration_done()

    dap_client.wait_for_message(dap.StoppedEvent)
    dap_client.send(dap.TerminateRequest())

    dap_client.wait_for_message(dap.TerminateResponse)
    dap_client.wait_for_message(dap.TerminatedEvent)

    play_out = proc.wait_rc(2)
    stdout = play_out[0]
    play_out[1]

    assert "Debugger has requested the process to terminate" in stdout
    assert "ok=1" in stdout


def test_launch_with_terminate_multiple_plays(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- name: play 1
  hosts: localhost
  gather_facts: false
  tasks:
  - name: ping 1
    ping:

  - name: ping 2
    ping:

  - name: ping 3
    ping:

- name: play 2
  hosts: localhost
  gather_facts: false
  tasks:
  - name: ping 4
    ping:
"""
    )

    proc = dap_client.launch(playbook, playbook_dir=tmp_path)

    dap_client.set_breakpoints(playbook, 9)

    dap_client.configuration_done()

    dap_client.wait_for_message(dap.StoppedEvent)
    dap_client.send(dap.TerminateRequest())

    dap_client.wait_for_message(dap.TerminateResponse)
    dap_client.wait_for_message(dap.TerminatedEvent)

    play_out = proc.wait_rc(2)
    stdout = play_out[0]
    play_out[1]

    assert "PLAY [play 1]" in stdout
    assert "Debugger has requested the process to terminate" in stdout
    assert "PLAY [play 2]" not in stdout
    assert "ok=1" in stdout


def test_launch_with_tempdir(
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
) -> None:
    with DAPClient(request.node.name, temp_dir=tmp_path) as client:
        client.initialize()

        playbook = tmp_path / "main.yml"
        playbook.write_text(
            r"""
- hosts: localhost
  gather_facts: false
  tasks:
  - name: ping test
    ping:
"""
        )

        def check_launch(request: dap.RunInTerminalRequest) -> None:
            # An empty env makes VSCode run the command through /usr/bin/env.
            assert request.env is None

            launch_found = False
            for file in tmp_path.iterdir():
                if file.name.startswith("ansibug-launch-"):
                    assert request.args[0] == "/bin/sh"
                    assert str(file.absolute()) == request.args[1]
                    launch_found = True
                    break

            assert launch_found

        proc = client.launch(playbook, playbook_dir=tmp_path, check_request=check_launch)

        client.configuration_done()
        client.wait_for_end(proc)


def test_launch_with_prefix(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
) -> None:
    playbook = tmp_path / "main.yml"
    playbook.write_text(
        r"""
- hosts: localhost
  gather_facts: false
  tasks:
  - debug:
      msg: prefix value '{{ lookup("env", "ANSIBUG_PREFIX_TEST") }}'
"""
    )

    def check_request(req: dap.RunInTerminalRequest) -> None:
        # The prefix is in the launch script, not the terminal args.
        assert "env" not in req.args

    proc = dap_client.launch(
        playbook,
        playbook_dir=tmp_path,
        launch_options={"launchPrefix": ["env", "ANSIBUG_PREFIX_TEST=it's set"]},
        check_request=check_request,
    )
    dap_client.configuration_done()
    stdout, _ = dap_client.wait_for_end(proc)

    assert "prefix value 'it's set'" in stdout


def test_launch_with_slow_start(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    # Once the launch script has started there is no timeout for it to
    # connect. The prefix blocks until the test releases it after the
    # connectTimeout has passed, a timeout would have already sent an error.
    connect_timeout = 3.0
    started_file = tmp_path / "prefix.started"
    release_file = tmp_path / "prefix.release"
    proc = dap_client.launch(
        ping_playbook,
        playbook_dir=tmp_path,
        launch_options={
            "connectTimeout": connect_timeout,
            "launchPrefix": [
                "sh",
                "-c",
                'touch "$0.started" && while [ ! -e "$0.release" ]; do sleep 0.1; done && exec "$@"',
                str(tmp_path / "prefix"),
            ],
        },
        wait_for_launch=False,
    )

    _wait_for_file(started_file, proc)
    time.sleep(connect_timeout + 1)
    release_file.touch()

    dap_client.wait_for_message(dap.LaunchResponse)
    dap_client.wait_for_message(dap.InitializedEvent)
    dap_client.configuration_done()
    dap_client.wait_for_end(proc)


def test_launch_with_failed_prefix(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    proc = dap_client.launch(
        ping_playbook,
        playbook_dir=tmp_path,
        launch_options={"launchPrefix": ["sh", "-c", "echo prefix failed >&2 && exit 3"]},
        expected_terminated=True,
    )

    _, stderr = proc.communicate()
    assert proc.returncode == 3
    assert b"prefix failed" in stderr


def test_launch_with_prefix_hangup(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    # Closing the terminal sends SIGHUP to the process group, the launch fails
    # straight away rather than waiting on the prefix that has no timeout.
    pid_file = tmp_path / "script.pid"

    def hangup() -> None:
        end = time.monotonic() + 20
        while not pid_file.exists() or not pid_file.read_text().strip():
            if time.monotonic() > end:
                return
            time.sleep(0.1)
        os.killpg(os.getpgid(int(pid_file.read_text())), signal.SIGHUP)

    sender = threading.Thread(target=hangup)
    sender.start()
    try:
        proc = dap_client.launch(
            ping_playbook,
            playbook_dir=tmp_path,
            launch_options={
                "launchPrefix": ["sh", "-c", 'echo "$PPID" > "$0" && sleep 60 && exec "$@"', str(pid_file)],
            },
            expected_terminated=True,
        )
    finally:
        sender.join()

    proc.communicate()
    assert proc.returncode == 129


def _launch_waiting_prefix(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> AnsibleProcess:
    """Launches a process with a prefix that never runs Python."""
    ready_file = tmp_path / "prefix.ready"
    proc = dap_client.launch(
        ping_playbook,
        playbook_dir=tmp_path,
        launch_options={
            "launchPrefix": ["sh", "-c", 'touch "$0" && sleep 60 && exec "$@"', str(ready_file)],
        },
        wait_for_launch=False,
    )

    _wait_for_file(ready_file, proc)

    return proc


def _wait_for_file(path: pathlib.Path, proc: AnsibleProcess) -> None:
    end = time.monotonic() + 20
    while not path.exists():
        assert proc.poll() is None, f"Process ended before creating {path.name}\n{proc.format_output()}"
        assert time.monotonic() < end, f"Timed out waiting for {path.name}\n{proc.format_output()}"
        time.sleep(0.1)


def test_launch_terminate_before_connect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    proc = _launch_waiting_prefix(dap_client, tmp_path, ping_playbook)

    dap_client.send(dap.TerminateRequest(), dap.TerminateResponse)
    err = dap_client.wait_for_message(dap.ErrorResponse)
    assert err.command == dap.Command.LAUNCH
    assert err.message == "The launch was stopped before the ansible-playbook process connected"
    dap_client.wait_for_message(dap.TerminatedEvent)

    proc.communicate()
    assert proc.returncode == 143


def test_launch_disconnect_before_connect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    proc = _launch_waiting_prefix(dap_client, tmp_path, ping_playbook)

    dap_client.send(dap.DisconnectRequest(), dap.DisconnectResponse)
    dap_client.wait_for_message(dap.TerminatedEvent)

    proc.communicate()
    assert proc.returncode == 143


def test_launch_disconnect_without_terminate_before_connect(
    dap_client: DAPClient,
    tmp_path: pathlib.Path,
    ping_playbook: pathlib.Path,
) -> None:
    proc = _launch_waiting_prefix(dap_client, tmp_path, ping_playbook)

    dap_client.send(dap.DisconnectRequest(terminate_debuggee=False), dap.DisconnectResponse)
    dap_client.wait_for_message(dap.TerminatedEvent)

    time.sleep(1)
    assert proc.poll() is None
