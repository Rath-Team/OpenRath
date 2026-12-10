"""Floo backend: ``floo-sandbox`` SDK against the Floo sandbox service.

Requires the optional ``floo-sandbox`` package and a Floo API key in the
environment: ``FLOO_KEY`` (the name OpenRath registers for it), or
``FLOO_API_KEY``, the name the SDK itself reads. When only ``FLOO_KEY`` is
set it is bridged into ``FLOO_API_KEY`` before the SDK builds its client.
For a person's key, ``FLOO_ORG_ID`` (read by the SDK) names the org the
sandboxes act in.

Floo sandboxes keep their files in a workspace that needs no machine; a
micro-VM attaches only while a command runs. Tool paths are resolved under
``/workspace`` inside the sandbox. Two :class:`BackendSandboxSpec` fields do
not carry over from local-style backends: ``working_dir`` is not host-bound
(there is no host path on Floo), and file ``mode`` is accepted but not
applied by the SDK's filesystem API.

The implementation is async-native, like the OpenSandbox backend: the SDK's
``.aio`` forms of ``_aopen`` / ``_aclose`` / ``_adispatch`` run on
:class:`rath._async.runtime.OpenRathRuntime`'s shared loop, and a per-sandbox
:class:`asyncio.Lock` serialises ``exec`` calls on the same sandbox.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar

from rath.backend.abc import Backend, BackendSandbox, BackendSandboxSpec
from rath.backend.capabilities import Capabilities, IsolationLevel
from rath.backend.registry import register
from rath.backend.results import (
    CodeResult,
    CommandResult,
    FileContent,
    FileEntries,
    FileEntry,
    FileWriteResult,
    ToolExecutionFailure,
    ToolResult,
    tool_failure_from,
)
from rath.backend.tool_types import (
    BackendTool,
    BackendToolCodeRun,
    BackendToolCommandRun,
    BackendToolFilesExists,
    BackendToolFilesList,
    BackendToolFilesRead,
    BackendToolFilesWrite,
)
from rath.config.env import env_value

try:
    import floo_sandbox as _floo

    _SDK_AVAILABLE = True
except ImportError:  # pragma: no cover -- optional extra
    _SDK_AVAILABLE = False

_SUPPORTED_LANGUAGES: frozenset[str] = frozenset({"bash", "python"})

# Interpreter argv prefix per code-run language, run through ``Sandbox.exec``.
_CODE_ARGV: dict[str, tuple[str, ...]] = {
    "bash": ("bash", "-c"),
    "python": ("python3", "-c"),
}


def resolve_floo_api_key() -> str | None:
    """Resolve the Floo API key: ``FLOO_KEY`` first, then ``FLOO_API_KEY``.

    Read at call time via the central env registry rather than frozen at
    import, so a test or late ``os.environ`` change is honored.
    """
    return env_value("FLOO_KEY") or env_value("FLOO_API_KEY")


def _bridge_api_key_env() -> None:
    """Expose ``FLOO_KEY`` to the SDK, which reads ``FLOO_API_KEY`` itself."""
    key = env_value("FLOO_KEY")
    if key and not os.environ.get("FLOO_API_KEY"):
        os.environ["FLOO_API_KEY"] = key


@register("floo")
class FlooBackend(Backend):
    """Maps :class:`~rath.backend.tool_types.BackendTool` calls to Floo APIs.

    Commands and code runs use ``Sandbox.exec``; filesystem tools use
    ``Sandbox.filesystem``, which Floo answers from the sandbox workspace
    without booting a machine. Sandboxes are created on the ``openrath``
    Floo app (looked up with ``create_if_missing=True``). The default image
    is the SDK's Debian slim image; a ``BackendSandboxSpec.image`` string is
    treated as a registry tag, and ``entrypoint`` becomes the sandbox's own
    command, as ``Sandbox.create`` defines it.
    """

    name: ClassVar[str] = "floo"

    _DEFAULT_TIMEOUT: ClassVar[timedelta] = timedelta(minutes=10)
    _SANDBOX_ROOT: ClassVar[str] = "/workspace"
    _APP_NAME: ClassVar[str] = "openrath"

    _CAPABILITIES: ClassVar[Capabilities] = Capabilities(
        isolation=IsolationLevel.MICROVM,
        supports_command=True,
        supports_filesystem=True,
        supports_code_interpreter=True,
        cold_start_ms_p50=None,
        max_sandboxes=None,
    )

    _SUPPORTED_CALLS: ClassVar[frozenset[type[BackendTool]]] = frozenset(
        {
            BackendToolCommandRun,
            BackendToolFilesRead,
            BackendToolFilesWrite,
            BackendToolFilesList,
            BackendToolFilesExists,
            BackendToolCodeRun,
        }
    )

    def __init__(self) -> None:
        self._natives: dict[str, Any] = {}
        # Locks bind to the runtime loop when first created inside ``_adispatch``.
        self._exec_locks: dict[str, asyncio.Lock] = {}

    @classmethod
    def is_available(cls) -> bool:
        """Whether the SDK imports and a Floo API key is configured.

        Cheap by contract: no network call is made.
        """
        if not _SDK_AVAILABLE:
            return False
        return resolve_floo_api_key() is not None

    @classmethod
    def capabilities(cls) -> Capabilities:
        return cls._CAPABILITIES

    @classmethod
    def supported_calls(cls) -> frozenset[type[BackendTool]]:
        return cls._SUPPORTED_CALLS

    def sandbox_count(self) -> int:
        return len(self._natives)

    async def _aopen(self, spec: BackendSandboxSpec | None = None) -> BackendSandbox:
        if not _SDK_AVAILABLE:  # pragma: no cover -- ``is_available()`` gate
            raise RuntimeError(
                "floo-sandbox SDK is not installed; "
                "install with `pip install openrath[floo]`"
            )
        _bridge_api_key_env()
        timeout = (
            spec.timeout
            if spec is not None and spec.timeout is not None
            else self._DEFAULT_TIMEOUT
        )
        env = dict(spec.env) if spec is not None and spec.env is not None else None
        entrypoint = (
            list(spec.entrypoint)
            if spec is not None and spec.entrypoint is not None
            else []
        )
        image = (
            _floo.Image.from_registry(spec.image)
            if spec is not None and spec.image
            else _floo.Image.debian_slim()
        )
        app = await _floo.App.lookup.aio(self._APP_NAME, create_if_missing=True)
        native = await _floo.Sandbox.create.aio(
            *entrypoint,
            app=app,
            image=image,
            env=env,
            timeout=int(timeout.total_seconds()),
        )
        await native.filesystem.make_directory.aio(self._SANDBOX_ROOT)
        handle = native.object_id
        self._natives[handle] = native
        return BackendSandbox(backend=self, handle=handle, spec=spec)

    async def _aclose(self, sandbox: BackendSandbox) -> None:
        if sandbox.closed:
            return
        sandbox.closed = True
        native = self._natives.pop(sandbox.handle, None)
        self._exec_locks.pop(sandbox.handle, None)
        if native is not None:
            await native.terminate.aio()

    async def _adispatch(
        self, sandbox: BackendSandbox, call: BackendTool
    ) -> ToolResult | bool:
        if sandbox.closed:
            return ToolExecutionFailure(
                kind="sandbox_closed",
                message=f"backend sandbox {sandbox.handle!r} is already closed",
            )
        native = self._natives.get(sandbox.handle)
        if native is None:
            return ToolExecutionFailure(
                kind="sandbox_closed",
                message="native sandbox handle is missing; cannot dispatch",
            )
        try:
            return await self._dispatch_coro(sandbox.handle, native, call)
        except TimeoutError as exc:
            return tool_failure_from("timeout", exc)
        except Exception as exc:
            return tool_failure_from("dispatch_error", exc)

    async def _dispatch_coro(
        self, handle: str, native: Any, call: BackendTool
    ) -> ToolResult | bool:
        match call:
            case BackendToolCommandRun():
                async with self._exec_lock_for(handle):
                    return await self._command_run(native, call)
            case BackendToolFilesRead():
                return await self._files_read(native, call)
            case BackendToolFilesWrite():
                return await self._files_write(native, call)
            case BackendToolFilesList():
                return await self._files_list(native, call)
            case BackendToolFilesExists():
                return await self._files_exists(native, call)
            case BackendToolCodeRun():
                async with self._exec_lock_for(handle):
                    return await self._code_run(native, call)
            case _:
                return ToolExecutionFailure(
                    kind="unsupported_tool",
                    message=(
                        f"backend {self.name!r} does not support backend tool payload "
                        f"{type(call).__name__!r}"
                    ),
                    detail=type(call).__name__,
                )

    def _exec_lock_for(self, handle: str) -> asyncio.Lock:
        """Return the per-sandbox exec lock, creating it lazily on the runtime loop."""
        lock = self._exec_locks.get(handle)
        if lock is None:
            lock = asyncio.Lock()
            self._exec_locks[handle] = lock
        return lock

    def _resolve(self, path: str) -> str:
        """Resolve ``path`` under :attr:`_SANDBOX_ROOT` unless already absolute."""
        if path.startswith("/"):
            return path
        if path in (".", "./"):
            return self._SANDBOX_ROOT
        if path.startswith("./"):
            path = path[2:]
        return f"{self._SANDBOX_ROOT}/{path}"

    async def _exec(
        self,
        native: Any,
        argv: list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> tuple[int, bytes, bytes, float]:
        """Run ``argv`` via ``Sandbox.exec``; return exit code, output, elapsed ms."""
        start = time.perf_counter()
        process = await native.exec.aio(
            *argv,
            text=False,
            workdir=self._resolve(cwd) if cwd is not None else self._SANDBOX_ROOT,
            env=env,
            timeout=int(timeout) if timeout is not None else None,
        )
        stdout, stderr, exit_code = await asyncio.gather(
            process.stdout.read.aio(),
            process.stderr.read.aio(),
            process.wait.aio(),
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return exit_code, stdout, stderr, elapsed_ms

    async def _command_run(
        self, native: Any, call: BackendToolCommandRun
    ) -> CommandResult | ToolExecutionFailure:
        """Run a shell command; stdin is not supported."""
        if call.stdin is not None:
            return ToolExecutionFailure(
                kind="unsupported_tool",
                message=f"backend {self.name!r} does not support stdin on commands.run",
                detail="BackendToolCommandRun",
            )
        argv = (
            ["bash", "-c", call.cmd]
            if isinstance(call.cmd, str)
            else [str(part) for part in call.cmd]
        )
        exit_code, stdout, stderr, elapsed_ms = await self._exec(
            native,
            argv,
            cwd=call.cwd,
            env=dict(call.env) if call.env is not None else None,
            timeout=call.timeout,
        )
        return CommandResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            elapsed_ms=elapsed_ms,
        )

    async def _files_read(self, native: Any, call: BackendToolFilesRead) -> FileContent:
        path = self._resolve(call.path)
        try:
            if call.encoding is None:
                return FileContent(data=await native.filesystem.read_bytes.aio(path))
            return FileContent(
                data=await native.filesystem.read_text.aio(path)
            )
        except Exception as exc:
            msg = str(exc).lower()
            if "not found" in msg or "no such file" in msg or "404" in msg:
                return tool_failure_from("file_not_found", exc, detail=str(path))
            return tool_failure_from("sandbox_sdk_error", exc)

    async def _files_write(
        self, native: Any, call: BackendToolFilesWrite
    ) -> FileWriteResult:
        path = self._resolve(call.path)
        payload = call.data.encode("utf-8") if isinstance(call.data, str) else call.data
        # The SDK filesystem has no mode parameter; ``call.mode`` is accepted
        # for interface parity and not applied (see the module docstring).
        await native.filesystem.write_bytes.aio(payload, path)
        return FileWriteResult(bytes_written=len(payload))

    async def _files_list(self, native: Any, call: BackendToolFilesList) -> FileEntries:
        path = self._resolve(call.path)
        infos = await native.filesystem.list_files.aio(path)
        entries = [
            FileEntry(
                name=Path(info.path).name,
                path=info.path,
                is_dir=info.is_dir(),
            )
            for info in infos
        ]
        entries.sort(key=lambda e: e.name)
        return FileEntries(entries=tuple(entries))

    async def _files_exists(self, native: Any, call: BackendToolFilesExists) -> bool:
        path = self._resolve(call.path)
        try:
            await native.filesystem.stat.aio(path)
        except Exception:
            return False
        return True

    async def _code_run(self, native: Any, call: BackendToolCodeRun) -> CodeResult:
        if call.language not in _SUPPORTED_LANGUAGES:
            return ToolExecutionFailure(
                kind="unsupported_tool",
                message=(
                    f"backend {self.name!r} does not support language {call.language!r}"
                ),
                detail=call.language,
            )
        argv = [*_CODE_ARGV[call.language], call.code]
        exit_code, stdout, stderr, _elapsed_ms = await self._exec(
            native,
            argv,
            cwd=None,
            env=None,
            timeout=call.timeout,
        )
        error: str | None = None
        if exit_code != 0:
            error = (
                stderr.decode("utf-8", errors="replace")
                if stderr
                else f"code execution failed with exit code {exit_code}"
            )
        return CodeResult(text=None, stdout=stdout, stderr=stderr, error=error)
