# Debug Adapter
This library is a Python based implementation of the [Debug Adapter Protocol](https://microsoft.github.io/debug-adapter-protocol/) (DAP) from Microsoft.
It is designed to create a universal debugger for Ansible playbooks that can be used by any client that implements DAP.
Currently the only tested client is with `Visual Studio Code` through the `ansibug` VSCode extension so this guide uses examples from that.
You can find this extension at but it can also be installed directly through the VSCode or VSCodium's extension viewer:

+ [ansibug VSCode Marketplace](https://marketplace.visualstudio.com/items?itemName=jborean.ansibug)
+ [ansibug OpenVSX Registry](https://open-vsx.org/extension/jborean/ansibug)

There is a brief [video demo](https://youtu.be/pd2XGRbmt9A) that goes through some of the features of the debugger with Visual Studio Code.

During this preview period the behavior and functionality of the debugger may change based on user feedback.
Any changes will be documented in the changelog as new releases are pushed out.

Any feedback should be provided through

+ [Issues](https://github.com/jborean93/ansibug/issues) for bugs
+ [Discussions](https://github.com/jborean93/ansibug/discussions) to discuss current behaviour and proposed alternatives

# Protocol Details
The `ansibug` library is specific a debug adapter implementation for Ansible.
It is in charge is understanding the messages sent by the client (VSCode) and handling them inside Ansible.

To understand more about `ansibug` and how it fits into the landscape of DAP see [protocol details](./protocol_details.md).

# How to Use
Installing `ansibug` by itself provides very little benefit as it is designed to be used with a DAP client like Visual Studio Code.
It is designed to be used in conjunction with a client like the `ansibug` extension in VSCode.

The first step is to install the `ansibug` Python library which can be done with the following:

```bash
python -m pip install ansibug
```

From there you can install the `ansibug` VSCode extension by searching for it in the Extensions tab.

Once installed a playbook can be debugged by configuring a [Launch Configuration](https://code.visualstudio.com/docs/editor/debugging#_launch-configurations).
There are four default samples you can use as a template, for example the `Ansibug: Launch Current File` is a template that can be used to debug the current playbook file opened in the editor.

![vscode_launch_configuration](./images/vscode_launch_configuration.png){ width="664" }

See [Debug Configurations](#debug-configurations) for more information on the launch vs attach types and the options that can be specified in the configuration json settings.

It is also possible to automatically launch the opened playbook file with F5 if `launch.json` does not exist or it contains no launch configurations.

## Debug from the Playbook
It is possible to debug a playbook directly in the editor without having to setup a launch configuration by using the code lens with the `Debug` and `Debug with Args...` actions.
`Debug with Args...` prompts for the `ansible-playbook` arguments, like `-e my_var=hello` or `--limit web1`, and remembers them for that playbook.

<video src="./images/codelens_debug.mp4" poster="./images/codelens_debug.png" width="960" height="600" autoplay loop muted playsinline controls preload="metadata"></video>

The commands `Ansibug: Save Ansible Playbook Arguments as Launch Configuration` and `Ansibug: Clear Saved Ansible Playbook Arguments` creates a `launch.json` configuration with the saved arguments or clears them respectively.
Set `ansibug.showCodeLens` to `false` to hide the code lens actions above the playbook.

## Python Interpreter
As `ansibug` needs to be installed in a Python environment, the VSCode extension will attempt to find the correct Python interpreter in a few different locations:

1. As set by the `ansibug.interpreterPath` setting
2. As set by the `ansible.python.interpreterPath` setting of the [Ansible extension](https://marketplace.visualstudio.com/items?itemName=redhat.ansible)
3. The environment selected in the [Python Environments extension](https://marketplace.visualstudio.com/items?itemName=ms-python.vscode-python-envs)
4. The environment selected in the [Python extension](https://marketplace.visualstudio.com/items?itemName=ms-python.python)
5. The `.venv` virtual environment in the workspace folder
6. The `venv` virtual environment in the workspace folder
7. `python3` and then `python` from `PATH`

The `ansibug.interpreterPath` and `ansible.python.interpreterPath` settings can be an absolute path, or a path relative to the workspace folder.
They can use the `${workspaceFolder}` variable for the path of the workspace folder, or be just a name like `python3` to look it up in `PATH`.
The settings are read from the workspace folder of the playbook being debugged so each folder in a multi-root workspace can use a different interpreter.
If `1` or `2` is set but the interpreter cannot be found, or `ansibug` and `ansible-core` are not installed in it, the debug session will fail to start instead of moving on.
Otherwise each of the remaining locations is tried in order until one that has `ansibug` and `ansible-core` installed is found, failing if none do.

The `Ansibug` output channel logs the interpreters tried, the one used with its Python, `ansibug` and `ansible-core` versions, and the exit status of the debug adapter.
Use these logs to see why a debug session fails to start.

# Features
Using `ansibug` with a playbook can expose the following features:

|Feature|Notes|
|-|-|
|[Breakpoints](./breakpoints.md)|Supports conditional breakpoints, hit conditions, logpoints, and function breakpoints|
|[Stepping](./stepping.md)|Stepping in/out/over on tasks|
|[Multiple Hosts](./threads_and_frames.md)|A host is seen as a `thread`|
|[Variables and Watching](./variables.md)|Can get and set variables|
|[Debug Evaluation](./repl.md)|A repl console that can perform actions like templating|

The debugger hooks into the task processing of whatever strategy the play uses, including custom ones.

# Debug Configurations
There are 2 debug configurations supported by this adapter:

+ Launch
+ Attach
    + By process id
    + By address

The majority of the cases will use the `Launch` configuration as it is simpler to use and covers the main use cases of Ansible debugging.

## Launch
The launch configuration will have the adapter launch a new `ansible-playbook` process and connect to it as it runs.
This will most likely be the more common configuration run by the adapter as it's simple to configure and run.
The Ansible output will be shown in realtime by the client and the debug lifetime is tied to that process spawned.

A launch configuration supports the following arguments:

|Options|Required|Default|Info|
|-|-|-|-|
|`playbook`|Y||The playbook to debug|
|`args`|||Extra arguments for the `ansible-playbook` process|
|`cwd`|||The working directory for the `ansible-playbook` process|
|`env`|||Extra environment variables for the `ansible-playbook` process, a `null` value unsets the variable|
|`envFile`|||Path to a file of environment variables for the `ansible-playbook` process, see [Environment File](#environment-file)|
|`connectTimeout`||5.0|The timeout, in seconds, to wait for the client to start the launch process, once started there is no timeout for `ansible-playbook` to connect|
|`launchPrefix`|||A command, and its arguments, to run the `ansible-playbook` process through, see [Launch Prefix](#launch-prefix)|
|`pathMappings`|||List of path mappings, see [Path Mappings](./remote_debugging.md#path-mappings)|
|`logFile`|||The path to file to log the debug code.|
|`logLevel`||info|The logging level, can be `info`, `debug`, `warning`, `error`.|

### Environment File
The `envFile` option is provided by the [vscode-ansibug](https://github.com/jborean93/vscode-ansibug) VSCode extension and not `ansibug` itself.
The extension reads the file and merges it into `env` before starting the debug session, other clients need to set the environment variables through `env` instead.

A relative path is resolved from the workspace folder and the file is read after the `preLaunchTask` has run, so a task can be used to generate it dynamically.
When an environment value appears in both the `envFile` and `env` entry, the value in `env` takes precedence over the file or existing environment.

```json
{
    "name": "Ansibug: Launch with envFile",
    "type": "ansible",
    "request": "launch",
    "playbook": "${file}",
    "preLaunchTask": "generate-env",
    "envFile": "${workspaceFolder}/ansible.env.json"
}
```

The file format is chosen by the file extension:

+ A `.json` file must be a JSON dictionary of string values, or `null` to unset the variable, and the values are used as is
+ Any other file uses the dotenv format of `KEY=value` lines with `${VAR}` substitution from earlier lines in the file and the VSCode environment

See the [extension README](https://github.com/jborean93/vscode-ansibug#readme) for the full dotenv syntax.

### Launch Prefix
The `launchPrefix` option is a command and its arguments as a list that the `ansible-playbook` process is run through.
The Python command that runs `ansible-playbook` and its arguments are added to the end of the list so the prefix acts as a option that can be run before the playbook itself starts.
It can be used for tools that set up the environment and then run a command, like `alai run --`, `uv run --`, or `direnv exec .`.

```json
{
    "name": "Ansibug: Launch with alai",
    "type": "ansible",
    "request": "launch",
    "playbook": "${file}",
    "launchPrefix": ["alai", "run", "--"]
}
```

The Python interpreter used is still the one running the debug adapter, the prefix command must run the command it is given and not replace it with another Python interpreter.
The interpreter is chosen when the debug adapter starts, before the prefix runs, so it must already have `ansibug` and `ansible-core` installed.
For a prefix like `uv run --` that syncs a virtual environment, run `uv sync` once to create the environment before debugging, the prefix then keeps it in sync on each launch.
The prefix command can take as long as it needs to start `ansible-playbook`, like when it installs collections first or prompts for input.
If the prefix command or `ansible-playbook` ends before it connects, the launch fails and the error is shown in the terminal.
If it stops responding before it connects, stop the debug session or press `Ctrl+C` in the terminal.

The `ansibug` VSCode extension has the `ansibug.launchPrefix` setting to set this for every launch configuration in a workspace, including the `Debug` code lens actions.

## Attach
The attach configuration is used to connect the debug client to an existing `ansible-playbook` process spawned by `ansibug`.
Attach is typically designed when trying to debug a playbook running on another host.
See [Remote Debugging](./remote_debugging.md) for more details on how to do this.
There are two common ways to specify the process to connect to:

+ By process id
    + Must be a process on the same host
+ By address
    + Can be a Unix Domain Socket path, or
    + A TCP hostname and port

As the attach process requires the debugging components to be enabled, Ansible **MUST** be started through `ansibug`.

```bash
# Replace ... with the same arguments for ansible-playbook ...
python -m ansibug listen ...
```

By default the listening process will use the address `uds://` to setup the listening socket.
This address is shorthand for creating a Unix Domain Socket under the temporary directory of the host, typically `/tmp/ansibug-dap-*`.
A custom address can be specified with `--addr` in the following formats:

|Address|Listen Only|Description|
|-|-|-|
|`uds://`|Y|Creates a UDS at the temp directory specified by Python with a unique filename, typically `/tmp/ansibug-dap-${UUID}`|
|`uds://filename`|N|A UDS `filename` under the temporary directory specified by Python, typically `/tmp`|
|`uds:/tmp/filename`|N|A UDS at `/tmp/filename`|
|`uds:///tmp/filename`|N|Same as the above|
|`tcp://`|Y|Binds to all IP interfaces with a random port|
|`tcp://:0`|Y|Same as `tcp://`, specifying port `0` for any option will choose a random port|
|`tcp://:1234`|Y|Binds to all IP interfaces with port `1234`|
|`tcp://hostname:1234`|N|Connects to `hostname` with port `1234`|
|`tcp://192.168.1.1:1234`|N|Connects to `192.168.1.1` with port `1234`|
|`tcp://[2001::1]:1234`|N|Connects to the IPv6 address `2001::1` with port `1234`|

Entries with `Listen Only` can only be used for starting a listening process.
The entries that are not `Listen Only` are designed for connecting using the attach configuration address described below.

As the listening process starts it will display both the process id as well as the address it is listening on.

> Ansibug listener has been configured for process PID 30011 on 'uds:///tmp/ansibug-dap-45a1d94e-8bc3-4b79-93a2-3857e30f7ebf'

The process will then wait until the debug client connects to it to start the playbook unless `--no-wait` is specified.
The client debug configuration can either specify `{"processId": 30011}` or `{"address": "tcp://localhost:34419"}` as part of the attach arguments, one of these options must be set.
If using the `processId`, the debug client will lookup the address details under `/tmp/ansibug-pid-$processId` created by the process.
Once connected the process will resume with the debug client connected.

An attach configuration supports the following arguments:

|Options|Required|Default|Info|
|-|-|-|-|
|`processId`|||The local process id to attach to|
|`address`|||The socket address to attach to|
|`connectTimeout`||5.0|The timeout, in seconds, to wait to attach to the process|
|`useTls`||false|Wraps the socket with TLS, see [TLS](./remote_debugging.md#tls)|
|`tlsVerification`||verify|TLS verification settings, sett [TLS](./remote_debugging.md#tls)|
|`pathMappings`|||List of path mappings, see [Path Mappings](./remote_debugging.md#path-mappings)|

_Note: Specifying `processId` will override the value for `address`._

# Logging
In case something goes wrong, it is possible to add logging for both the DA Server and Debuggee side.
To log the DA Server components the specify `--log-file` and optionally `--log-level` when calling `python -m ansibug dap`.
As this is a core component of how the debug client interacts with `ansibug`, actually setting these options are client specified.

To enable logging for the Debuggee side with a launch configuration the following launch arguments can be set:

```json
{
  "logFile": "/tmp/ansibug-debuggee.log",
  "logLevel": "debug"
}
```

Setting the log for launch is done through the `--log-file` and `--log-level` args with `python -m ansibug listen` command.
