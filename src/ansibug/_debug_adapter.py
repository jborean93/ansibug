# Copyright (c) 2022 Jordan Borean
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import annotations

import base64
import dataclasses
import functools
import io
import json
import logging
import os
import pathlib
import shlex
import signal
import sys
import tempfile
import threading
import traceback
import types
import typing as t

from . import dap as dap
from ._debuggee import (
    DebugConfiguration,
    ExceptionBreakpointType,
    PathMapping,
    PlaybookProcessInfo,
    get_pid_info_path,
)
from ._logging import LogLevel, configure_file_logging
from ._mp_queue import ClientMPQueue, MPProtocol, MPQueue, ServerMPQueue
from ._socket_helper import CancelledError
from ._tls import create_client_tls_context

log = logging.getLogger(__name__)

# Signals the launched process sends to the launch queue. Each is a new
# connection that sends the signal and closes. The started signal is followed
# by the launch script's PID.
_LAUNCH_SCRIPT_STARTED = b"S"
_LAUNCH_EXITED = b"X"


def start_dap(
    log_file: pathlib.Path | None = None,
    log_level: LogLevel = "info",
    temp_dir: pathlib.Path | None = None,
) -> None:
    if log_file:
        configure_file_logging(log_file, log_level)

    log.info("DAP starting")
    try:
        with DAServer(temp_dir) as da:
            da.start()
    except:
        log.exception("Exception when running DA Server")
        raise

    log.info("DAP ending")


def _wait_launch_signal(
    launch_queue: ServerMPQueue,
    expected: bytes,
    timeout: float = 0,
) -> bytes:
    """Wait for the expected launch signal.

    Returns:
        bytes: The data sent after the signal byte.

    Raises:
        CancelledError: Another signal was received, like EXITED.
        TimeoutError: The signal was not received in time.
    """
    signal_data = launch_queue.recv_signal(timeout=timeout)
    if signal_data[:1] != expected:
        log.debug("Received launch signal %r while waiting for %r", signal_data, expected)
        raise CancelledError()

    return signal_data[1:]


@dataclasses.dataclass(frozen=True)
class AttachArguments:
    """Arguments for AttachRequest.

    These are the known arguments for attach request. See the from_json method
    to see the default values. There are two ways to specify a process for
    attach; through the local process id or with the manual socket address and
    port.

    If the process_id is specified, the code will attempt to lookup the
    connection details of that process stored in a local temporary file under
    the PID identifier.

    If the address and port is specified, ensure use_tls is set to whether the
    socket server is expecting TLS or not.

    If TLS client authentication is required by the server the tls_cert must
    be set to the path of a PEM encoded certificate. This file can include both
    the certificate and key, if the key is separate use tls_key to specify that
    file.

    Args:
        process_id: The local ansible-playbook process to attach to.
        address: The socket address to connect to.
        connect_timeout: The timeout in seconds for the debug adapter to wait
            for when attempting to connect to the ansible-playbook process.
        use_tls: Whether to use TLS or not.
        tls_verification: The TLS verification settings.
        tls_cert: The certificate to use for client authentication if required
            by the server.
        tls_key: The certificate key if stored in a separate file.
        tls_key_password: The password for the certificate key if needed.
        path_mappings: A list of paths to map between a local and remote root.
    """

    process_id: int | None
    address: str
    connect_timeout: float
    use_tls: bool
    tls_verification: t.Literal["verify", "ignore"] | str
    tls_cert: str | None
    tls_key: str | None
    tls_key_password: str | None
    path_mappings: list[PathMapping]

    def get_connection_tuple(self) -> tuple[str, bool]:
        """Gets the address and use_tls settings for this request."""
        if self.process_id is not None:
            pid_path = get_pid_info_path(self.process_id)
            if not pid_path.exists():
                raise ValueError(f"Failed to find process pid file at '{pid_path}'")

            proc_json = json.loads(pid_path.read_text())
            proc_info = PlaybookProcessInfo.from_json(proc_json)

            return (proc_info.address, proc_info.use_tls)

        elif self.address:
            return (self.address, self.use_tls)

        else:
            raise ValueError("Expected processId or address/port to be specified for attach.")

    @classmethod
    def from_json(
        cls,
        data: dict[str, t.Any],
    ) -> AttachArguments:
        path_mappings = []
        for mapping in data.get("pathMappings", []):
            path_mappings.append(
                PathMapping(
                    local_root=mapping["localRoot"],
                    remote_root=mapping["remoteRoot"],
                )
            )

        return AttachArguments(
            process_id=data.get("processId", None),
            address=data.get("address", ""),
            connect_timeout=float(data.get("connectTimeout", 5.0)),
            use_tls=bool(data.get("useTls", False)),
            tls_verification=data.get("tlsVerification", "verify"),
            tls_cert=data.get("tlsCertificate", None),
            tls_key=data.get("tlsKey", None),
            tls_key_password=data.get("tlsKeyPassword", None),
            path_mappings=path_mappings,
        )


@dataclasses.dataclass(frozen=True)
class LaunchArguments:
    """Arguments for LaunchRequest.

    These are the known arguments for launch request. See the from_json method
    to see the default values. A launch request will spawn a new
    ansible-playbook process through 'python -m ansibug connect ...' which sets
    up the new process to talk to the debug adapter server.

    Args:
        playbook: The playbook to launch.
        args: Extra arguments to run with ansible-playbook.
        cwd: The working directory to launch ansible-playbook with.
        env: Extra environment variables to use when launching the process.
        console: The console type to use.
        connect_timeout: The timeout in seconds to wait for the client to start
            the launch script.
        launch_prefix: A command, and its arguments, to run the
            ansible-playbook process through.
        path_mappings: A list of paths to map between a local and remote root.
        log_file: Path to a local file to log ansibug details to.
        log_level: The level of logging to use.
    """

    playbook: str
    args: list[str]
    cwd: str
    env: dict[str, str | None]
    console: t.Literal["integrated", "external"]
    connect_timeout: float
    launch_prefix: list[str]
    path_mappings: list[PathMapping]
    log_file: str | None
    log_level: LogLevel

    @classmethod
    def from_json(
        cls,
        data: dict[str, t.Any],
    ) -> LaunchArguments:
        if not (playbook := data.get("playbook", None)):
            raise ValueError("Expected playbook to be specified for launch.")

        console = data.get("console", "integratedTerminal")
        console_kind: t.Literal["external", "integrated"]
        if console == "integratedTerminal":
            console_kind = "integrated"
        elif console == "externalTerminal":
            console_kind = "external"
        else:
            raise ValueError(f"Unknown console value '{console}' - expected integratedTerminal or externalTerminal.")

        launch_prefix: t.Any = data.get("launchPrefix", [])
        if not isinstance(launch_prefix, list) or not all(
            isinstance(a, str) for a in t.cast(list[t.Any], launch_prefix)
        ):
            raise ValueError(f"Expected launchPrefix to be a list of strings but got {launch_prefix!r}.")

        path_mappings = []
        for mapping in data.get("pathMappings", []):
            path_mappings.append(
                PathMapping(
                    local_root=mapping["localRoot"],
                    remote_root=mapping["remoteRoot"],
                )
            )

        return LaunchArguments(
            playbook=playbook,
            args=data.get("args", []),
            cwd=data.get("cwd", ""),
            env=data.get("env", {}),
            console=console_kind,
            connect_timeout=float(data.get("connectTimeout", 5.0)),
            launch_prefix=t.cast(list[str], launch_prefix),
            path_mappings=path_mappings,
            log_file=data.get("logFile", None),
            log_level=data.get("logLevel", "info"),
        )


@dataclasses.dataclass
class _RunInTerminalDetails:
    request: dap.LaunchRequest
    debuggee: ServerMPQueue
    arguments: LaunchArguments
    launch_queue: ServerMPQueue
    launch_file: str
    # Set once the launch script has started.
    pid: int | None = None
    # Set when the client stopped the launch before the debuggee connected.
    cancel_message: str | None = None


class DAProtocol(MPProtocol):
    def __init__(
        self,
        server: DAServer,
    ) -> None:
        self._server = server

    def on_msg_received(
        self,
        msg: dap.ProtocolMessage,
    ) -> None:
        self._server.send_to_client(msg)

    def connection_closed(
        self,
        exp: Exception | None,
    ) -> None:
        self._server.stop(exp, from_debuggee=True)


class DAServer:
    def __init__(
        self,
        temp_dir: pathlib.Path | None = None,
    ) -> None:
        self._adapter = dap.DebugAdapterConnection()

        self._proto = DAProtocol(self)
        self._debuggee: MPQueue | None = None
        # The launch waiting for the debuggee to connect.
        self._launch: _RunInTerminalDetails | None = None
        self._incoming_requests: dict[int, dap.Request] = {}
        self._run_in_response_data: dict[int, _RunInTerminalDetails] = {}
        self._temp_dir = temp_dir
        self._terminated_sent = False
        # The client's capabilities, some features must only be used if the
        # client supports them.
        self._client: dap.InitializeRequest | None = None
        # The stdin thread, launch wait thread, and debuggee recv thread all
        # write to the client and change the connection state.
        self._send_lock = threading.Lock()

    def __enter__(self) -> DAServer:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None = None,
        exception_value: BaseException | None = None,
        traceback: types.TracebackType | None = None,
        **kwargs: t.Any,
    ) -> None:
        self.stop(exp=exception_value)

    def start(self) -> None:
        """Start DA Server.

        Starts the DA server and continues to read from stdin for messages sent
        by the client. This continues until the client has sent the disconnect
        message.
        """
        # The raw stream so read() returns what's available rather than waiting for the full 4096 bytes.
        stdin = t.cast(io.BufferedReader, sys.stdin.buffer).raw
        adapter = self._adapter

        is_connected = True
        while is_connected:
            data = stdin.read(4096)
            if not data:
                log.info("Client closed stdin without sending a disconnect request")
                break

            if log.isEnabledFor(logging.DEBUG):
                log.debug("STDIN: %r", data)
            adapter.receive_data(data)

            while msg := self._next_message():
                # Trace each request from the client so we can return an
                # ErrorMessage if there was a critical failure.
                if isinstance(msg, dap.Request):
                    self._incoming_requests[msg.seq] = msg

                if isinstance(msg, dap.DisconnectRequest):
                    # The debuggee may not be present if the launch failed.
                    is_connected = False
                    if self._debuggee:
                        self._send_disconnect(msg, self._debuggee)

                    elif (launch := self._launch) and msg.terminate_debuggee is not False:
                        self._terminate_launch(launch)

                elif isinstance(msg, dap.Request) and self._debuggee:
                    try:
                        self._debuggee.send(msg)
                    except (CancelledError, OSError):
                        log.debug("Debuggee is disconnected, cannot forward %s", msg.command.value)
                        self._process_msg(msg)

                else:
                    self._process_msg(msg)

    def stop(
        self,
        exp: BaseException | None = None,
        from_debuggee: bool = False,
    ) -> None:
        """Stops the debuggee connection.

        This stops the debuggee connection and marks all the outstanding
        messages as done.

        Args:
            exp: If this is being stopped for an error, this is the exception
                details.
            from_debuggee: The stop is being called as the debuggee has
                disconnected.
        """
        # Both the debuggee recv thread and start() can get here at the same
        # time, take what each needs to process under the lock so only one
        # handles the outstanding requests and the TerminatedEvent.
        with self._send_lock:
            pending = list(self._incoming_requests.values())
            self._incoming_requests.clear()
            launch, self._launch = self._launch, None
            send_terminated = not self._terminated_sent
            self._terminated_sent = True

        for req in pending:
            # Ensure the DisconnectResponse is sent if there is an outstanding
            # request.
            if isinstance(req, dap.DisconnectRequest):
                self.send_to_client(dap.DisconnectResponse(request_seq=req.seq))

            elif exp:
                # For every incoming request relay the exception back to the
                # client for it to display to the end user.
                resp = dap.ErrorResponse(
                    command=req.command,
                    request_seq=req.seq,
                    message=f"Critical DAServer exception received\n{traceback.format_exc()}",
                )
                self.send_to_client(resp)

        if not from_debuggee and self._debuggee:
            self._debuggee.stop()
            self._debuggee = None

        if launch:
            # Cancels the launch wait thread if it is still waiting.
            launch.debuggee.stop()
            launch.launch_queue.stop()

        if send_terminated:
            self.send_to_client(dap.TerminatedEvent())

    def send_to_client(
        self,
        msg: dap.ProtocolMessage,
    ) -> int:
        stdout = sys.stdout.buffer

        with self._send_lock:
            req_no = self._adapter.queue_msg(msg)
            data = self._adapter.data_to_send() or b""
            if log.isEnabledFor(logging.DEBUG):
                log.debug("STDOUT: %s", data.decode())

            stdout.write(data)
            stdout.flush()

            if isinstance(msg, dap.Response):
                self._incoming_requests.pop(msg.request_seq, None)

        return req_no

    def _debug_configuration(
        self,
        path_mappings: list[PathMapping],
    ) -> DebugConfiguration:
        """The configuration sent to ansible-playbook once it has connected."""
        return DebugConfiguration(
            path_mappings=path_mappings,
            supports_invalidated_event=bool(self._client and self._client.supports_invalidated_event),
        )

    def _next_message(self) -> dap.ProtocolMessage | None:
        """Gets the next client message, replying to any unknown request."""
        while True:
            try:
                return self._adapter.next_message()
            except dap.UnknownRequestError as e:
                log.warning("Client sent unknown request: %s", e)
                self.send_to_client(
                    dap.ErrorResponse(
                        command=e.command,
                        request_seq=e.seq,
                        message=f"ansibug does not support the {e.command} request",
                    )
                )

    def _send_disconnect(
        self,
        msg: dap.DisconnectRequest,
        debuggee: MPQueue,
    ) -> None:
        try:
            debuggee.send(msg)
        except (CancelledError, OSError):
            # The debuggee might have already disconnected.
            pass

        debuggee.stop()

        # No response is sent back to the client, is it done as part of the
        # shutdown to ensure it's sent before the TerminatedEvent.

    @functools.singledispatchmethod
    def _process_msg(self, msg: dap.ProtocolMessage) -> None:
        if isinstance(msg, dap.Request):
            # Requests for the debuggee that arrive before it is connected, or
            # after it has gone.
            self.send_to_client(
                dap.ErrorResponse(
                    command=msg.command,
                    request_seq=msg.seq,
                    message=f"The {msg.command.value} request needs a launched or attached playbook",
                )
            )

        else:
            log.warning("Ignoring unexpected %s message from the client", type(msg).__name__)

    @_process_msg.register
    def _(self, msg: dap.InitializeRequest) -> None:
        self._client = msg
        self.send_to_client(
            dap.InitializeResponse(
                request_seq=msg.seq,
                capabilities=dap.Capabilities(
                    exception_breakpoints_filters=[
                        dap.ExceptionBreakpointsFilter(
                            filter=ExceptionBreakpointType.ON_ERROR.value,
                            label="Uncaught Failures",
                            description="Break when the play will fail due to an unhandled failure.",
                            default=True,
                            supports_condition=True,
                            condition_description="An Ansible conditional, the task result is available as result.",
                        ),
                        dap.ExceptionBreakpointsFilter(
                            filter=ExceptionBreakpointType.ON_UNREACHABLE.value,
                            label="Unreachable Hosts",
                            description="Break when the play will fail due to an unreachable host error.",
                            default=True,
                            supports_condition=True,
                            condition_description="An Ansible conditional, the task result is available as result.",
                        ),
                        dap.ExceptionBreakpointsFilter(
                            filter=ExceptionBreakpointType.ON_SKIPPED.value,
                            label="Skipped Tasks",
                            description="Break when the preceding task was skipped",
                            default=False,
                            supports_condition=True,
                            condition_description="An Ansible conditional, the task result is available as result.",
                        ),
                    ],
                    supports_clipboard_context=True,
                    supports_completions_request=True,
                    # The ! repl commands are not word characters.
                    completion_trigger_characters=["!"],
                    supports_conditional_breakpoints=True,
                    supports_exception_filter_options=True,
                    supports_exception_info_request=True,
                    supports_configuration_done_request=True,
                    supports_evaluate_for_hovers=True,
                    supports_function_breakpoints=True,
                    supports_hit_conditional_breakpoints=True,
                    supports_log_points=True,
                    supports_restart_frame=True,
                    supports_set_variable=True,
                    # We could support suspend for debug in an attach but
                    # launch is harder as nothing can reattach to it. I'm not
                    # aware of any way to set this conditionally for the
                    # request so it's kept False for now.
                    supports_suspend_debuggee=False,
                    supports_terminate_debuggee=True,
                    supports_terminate_request=True,
                ),
            )
        )

    @_process_msg.register
    def _(self, msg: dap.AttachRequest) -> None:
        attach_args = AttachArguments.from_json(msg.arguments)
        addr, use_tls = attach_args.get_connection_tuple()

        ssl_context = None
        if use_tls:
            ssl_context = create_client_tls_context(
                attach_args.tls_verification,
                certfile=attach_args.tls_cert,
                keyfile=attach_args.tls_key,
                password=attach_args.tls_key_password,
            )

        self._debuggee = ClientMPQueue(
            addr,
            proto=lambda: self._proto,
            ssl_context=ssl_context,
        )

        self._debuggee.start(timeout=attach_args.connect_timeout)
        self.send_to_client(dap.AttachResponse(request_seq=msg.seq))
        self._debuggee.send(
            dap.OutputEvent(
                category=DebugConfiguration.OUTPUT_CATEGORY,
                output="",
                data=self._debug_configuration(attach_args.path_mappings).to_json(),
            )
        )

    @_process_msg.register
    def _(self, msg: dap.LaunchRequest) -> None:
        launch_args = LaunchArguments.from_json(msg.arguments)

        # This becomes self._debuggee once the launched process connects.
        debuggee = ServerMPQueue(
            "uds://",
            proto=lambda: self._proto,
        )

        # The launched process signals its progress by connecting to this queue
        # and sending a signal, see _LAUNCH_SCRIPT_STARTED. We use a UDS
        # because we can use select on it unlike files and connecting fails
        # straight away if the DA server is gone.
        launch_queue = ServerMPQueue("uds://", proto=MPProtocol)

        ansibug_args = [
            "-m",
            "ansibug",
            "connect",
            "--addr",
            debuggee.address,
        ]

        if launch_args.log_file is not None:
            ansibug_args.extend(
                [
                    "--log-file",
                    launch_args.log_file,
                    "--log-level",
                    launch_args.log_level,
                ]
            )

        python = shlex.quote(sys.executable)
        prefix = "".join(f"{shlex.quote(a)} " for a in launch_args.launch_prefix)
        run_ansibug = f'{prefix}{python} {" ".join(shlex.quote(c) for c in ansibug_args)} "$@"'

        # A temp script is used that will clean itself up as well as signal
        # our launch_queue when it starts and exits. The user doesn't see the
        # inner workings of ansibug and the launch wait knows when the client
        # has started the script, to stop it, and if it failed before
        # connecting.
        launch_script = f"""#!/bin/sh
set -e

LAUNCH_SOCK='{base64.b64encode(launch_queue.address[6:].encode()).decode()}'
NOTIFY_PY='
import base64
import socket
import sys

n = base64.b64decode(sys.argv[1]).decode()
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(n)
        s.sendall(sys.argv[2].encode())
except OSError:
    pass
'

# Isolated so the launch environment, like PYTHONPATH, doesn't affect it.
notify () {{
    {python} -I -S -c "$NOTIFY_PY" "$LAUNCH_SOCK" "$1"
}}

cleanup () {{
    notify {_LAUNCH_EXITED.decode()}
}}

# A signal exits through the EXIT trap so cleanup only runs once.
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 134' ABRT
trap 'exit 143' TERM

rm -f "$0"
notify "{_LAUNCH_SCRIPT_STARTED.decode()}$$"
{run_ansibug}
"""

        launch_fd, launch_file = tempfile.mkstemp(prefix="ansibug-launch-", dir=self._temp_dir)
        with os.fdopen(launch_fd, mode="w") as launch_writer:
            launch_writer.write(launch_script)

        log.debug("Created launch script at '%s' with\n%s", launch_file, launch_script)

        # Run through sh rather than exec'ing the file so a noexec temp dir works.
        playbook_args = ["/bin/sh", launch_file, launch_args.playbook]
        playbook_args.extend(launch_args.args)

        req_no = self.send_to_client(
            dap.RunInTerminalRequest(
                cwd=launch_args.cwd,
                kind=launch_args.console,
                args=playbook_args,
                title="Ansible Debug Console",
                # VSCode runs the command through /usr/bin/env when env is
                # set, even if it is empty.
                env=launch_args.env or None,
            )
        )
        # The remaining work is done in the RunInTerminalResponse from the
        # client, this stores the data needed for that to work.
        self._launch = self._run_in_response_data[req_no] = _RunInTerminalDetails(
            request=msg,
            debuggee=debuggee,
            arguments=launch_args,
            launch_queue=launch_queue,
            launch_file=launch_file,
        )

    @_process_msg.register
    def _(self, msg: dap.ErrorResponse) -> None:
        details = self._run_in_response_data.pop(msg.request_seq, None)
        if not details:
            log.warning("Ignoring unexpected ErrorResponse from the client: %s", msg.message)
            return

        # The script removes itself when run but the client never ran it.
        pathlib.Path(details.launch_file).unlink(missing_ok=True)
        self.send_to_client(
            dap.ErrorResponse(
                command=details.request.command,
                request_seq=details.request.seq,
                message=f"The client failed to start the ansible-playbook process: {msg.message}",
            )
        )
        self.stop()

    @_process_msg.register
    def _(self, msg: dap.RunInTerminalResponse) -> None:
        details = self._run_in_response_data.pop(msg.request_seq)

        # The wait is done in a thread so the client can still stop the
        # launch, the process can take any amount of time to connect.
        threading.Thread(
            target=self._wait_for_launch,
            args=(details,),
            name="DAServer launch wait",
        ).start()

    @_process_msg.register
    def _(self, msg: dap.TerminateRequest) -> None:
        # The debuggee handles this once connected, this is only called before.
        if launch := self._launch:
            self._terminate_launch(launch)
            self.send_to_client(dap.TerminateResponse(request_seq=msg.seq))

        else:
            self.send_to_client(
                dap.ErrorResponse(
                    command=msg.command,
                    request_seq=msg.seq,
                    message="The terminate request needs a launched or attached playbook",
                )
            )

    def _wait_for_launch(
        self,
        details: _RunInTerminalDetails,
    ) -> None:
        """Waits for the launched process to connect back to the DA server.

        The connectTimeout only applies to the client starting the launch
        script. Once started the process, and any launchPrefix, can take as
        long as it needs. The wait ends early when the script exits, or the
        client stops the launch with a terminate or disconnect request.
        """
        error: str | None = None
        try:
            connect_timeout = details.arguments.connect_timeout
            try:
                pid = _wait_launch_signal(
                    details.launch_queue,
                    _LAUNCH_SCRIPT_STARTED,
                    timeout=connect_timeout,
                )
            except TimeoutError:
                error = f"The client did not start the ansible-playbook process within {connect_timeout} seconds"
                raise

            details.pid = int(pid) if pid.isdigit() else None
            log.debug("Launch script %s has started, waiting for it to connect", details.pid)

            # Any connection to the launch queue from here is the EXITED
            # signal which cancels the wait.
            details.debuggee.start(cancel_queue=details.launch_queue)

        except CancelledError:
            if details.cancel_message:
                error = details.cancel_message
            else:
                log.debug("Launch cancel socket was connected, launched process has ended")
                error = (
                    "The ansible-playbook process ended before it connected to the debug adapter, check the "
                    "terminal output for errors. Ensure each launch argument is a separate entry in args."
                )

        except Exception as e:
            log.exception("Failed waiting for the launched process to connect")
            error = error or f"Failed waiting for the ansible-playbook process to connect: {e}"

        with self._send_lock:
            # stop() takes the launch if the client disconnected while waiting.
            is_current = self._launch is details
            if is_current:
                self._launch = None
                if not error:
                    self._debuggee = details.debuggee

        details.launch_queue.stop()
        if not is_current:
            log.debug("Launch was stopped while waiting for the debuggee")
            details.debuggee.stop()
            return

        if error:
            if details.pid is None:
                # The script removes itself when run but it never started.
                pathlib.Path(details.launch_file).unlink(missing_ok=True)

            details.debuggee.stop()
            self.send_to_client(
                dap.ErrorResponse(
                    command=details.request.command,
                    request_seq=details.request.seq,
                    message=error,
                )
            )
            self.stop()

        else:
            log.debug("Ansible process is connected to debug adapter")
            self.send_to_client(dap.LaunchResponse(request_seq=details.request.seq))
            details.debuggee.send(
                dap.OutputEvent(
                    category=DebugConfiguration.OUTPUT_CATEGORY,
                    output="",
                    data=self._debug_configuration(details.arguments.path_mappings).to_json(),
                )
            )

    def _terminate_launch(
        self,
        details: _RunInTerminalDetails,
    ) -> None:
        """Stops a launch that is waiting for the debuggee to connect."""
        details.cancel_message = "The launch was stopped before the ansible-playbook process connected"

        pid = details.pid
        if pid is not None:
            try:
                is_group_leader = os.getpgid(pid) == pid
            except ProcessLookupError:
                is_group_leader = False

            if is_group_leader:
                # A shell running the script in a terminal makes it the leader
                # of its own process group, the signal also reaches the prefix
                # and Python processes. The script's EXIT trap then cancels
                # the wait. Otherwise the group could be the client's, only
                # the wait is cancelled.
                log.debug("Sending SIGTERM to launch process group %d", pid)
                try:
                    os.killpg(pid, signal.SIGTERM)
                    return
                except OSError:
                    log.debug("Failed to signal launch process group %d", pid, exc_info=True)

            else:
                log.warning("Launch script %d is not a process group leader, it will not be stopped", pid)

        details.debuggee.stop()
        details.launch_queue.stop()
