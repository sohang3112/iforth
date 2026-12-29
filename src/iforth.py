import asyncio
import atexit
import importlib_metadata
import logging
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Literal, override

from ipykernel.kernelbase import Kernel
from ipykernel.ipkernel import IPythonKernel

__version__ = importlib_metadata.version("forth_kernel")

logger = logging.getLogger('forth_kernel')
logger.setLevel(logging.INFO)
log_file_path = Path.home() / '.jupyter' / 'forth_kernel.log'
log_file_path.parent.mkdir(parents=True, exist_ok=True)
logger.addHandler(logging.FileHandler(log_file_path))

def gforth_path() -> str:
    ans = os.environ.get("GFORTHPATH") or shutil.which('gforth')
    if ans is None:
        raise FileNotFoundError("GForth executable not found.")
    return ans

def print_terminal(text: str, stream: Literal['stdout', 'stderr']) -> None:
    """Print text to terminal."""
    getattr(sys, stream).write(text)

async def read_chunks(file, chunk_size: int, timeout: int):
    while True:
        try:
            chunk = await asyncio.wait_for(file.read(chunk_size), timeout=timeout)
            if not chunk:
                break
            yield chunk
        except asyncio.TimeoutError:
            break

async def skip_output_text(file, text: str) -> None:
    """Skip specific output text from file handle."""
    chunk = await file.read(len(text))
    if chunk.decode() != text:
        raise ValueError(f"Expected text: {text}, got: {chunk.decode()}")

PROMPTS = (' ok', ' compiled')
HOLDBACK = 16      # >= len(' compiled\n'), so a prompt is never printed early

def strip_prompt(text: str) -> str:
    """Remove GForth's trailing prompt, and the space separating it, from text."""
    stripped = text.rstrip()
    for prompt in PROMPTS:
        if stripped.endswith(prompt):
            return stripped[:-len(prompt)].rstrip(' \t')
    return text

class GForth:
    """Run Forth code using GForth.

    >>> async def test():
    ...     async with GForth() as gforth:
    ...         ans = await gforth.exec('3 0 1 2 + .', print_func=lambda text, stream: None)       # suppress output
    ...     print(ans.rstrip())
    >>> asyncio.get_event_loop().run_until_complete(test())
    .s <2> 3 0  ok
    """
    executable_path: str | None = None
    output_timeout = 0.3   # seconds, only for startup and interrupt
    poll_interval = 0.3    # how often to glance at stderr while waiting
    error_timeout = 0.05   # how long to wait for error text once suspected
    chunk_size = 64        # max output characters to print in one go

    def __init__(self, executable_path: str | None = None):
        self._process = None
        self._executable_path = executable_path
        self._atexit_registered = False

    def _resolve_executable(self) -> str:
        return self._executable_path or self.executable_path or gforth_path()

    def initialized(self) -> bool:
        return self._process is not None

    async def _spawn_process(self):
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == 'nt':
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        return await asyncio.create_subprocess_exec(self._resolve_executable(), **kwargs)

    async def start(self) -> None:
        """Start GForth process."""
        if self._process is None or self._process.returncode is not None:
            self._process = await self._spawn_process()
            if not self._atexit_registered:
                atexit.register(self.terminate)
                self._atexit_registered = True
            self.banner = ''.join([chunk.decode(errors='replace') async for chunk in read_chunks(self._process.stdout, self.chunk_size, timeout=self.output_timeout)])
            self.version = self.banner.partition(",")[0]
            logger.info("GForth version: %s", self.version)

    def terminate(self) -> int | None:
        """Terminate GForth process.
        
        @return: Exit code of the process.
        """
        if self._process is None:
            return None
        proc = self._process
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        exit_code = proc.returncode
        self._process = None
        return exit_code

    async def restart(self) -> None:
        """Terminate any existing GForth process and start a fresh one."""
        proc = self._process
        self.terminate()
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.output_timeout)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        await self.start()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_t, exc_v, exc_tb):
        self.terminate()

    async def _exec_code_line(self, cmd: str, print_func: Callable[[str, Literal['stdout', 'stderr']], None]) -> bool:
        """Execute a single line of Forth code.

        @param cmd: Forth code to execute.
        @param print_func: Function to print output. It receives an argument for whether stdout or stderr is to be used.
        @return: Whether the execution was successful (i.e. no error occurred).
        """
        self._process.stdin.write(cmd.encode() + b'\n')
        await self._process.stdin.drain()
        await skip_output_text(self._process.stdout, cmd)   # GForth echoes the command
        return await self._stream_until_prompt(print_func)

    async def _read_stderr(self) -> str:
        """Collect whatever GForth has written to stderr, if anything."""
        return ''.join([chunk.decode(errors='replace') async for chunk in
                        read_chunks(self._process.stderr,
                                    self.chunk_size, self.error_timeout)])

    async def _stream_until_prompt(self, print_func) -> bool:
        """Stream stdout to print_func until GForth's prompt, which is withheld.

        Waits indefinitely while GForth is working; returns False if it errored.
        """
        pending = ''
        while True:
            try:
                chunk = await asyncio.wait_for(
                    self._process.stdout.read(self.chunk_size),
                    timeout=self.poll_interval)
            except asyncio.TimeoutError:
                err = await self._read_stderr()     # quiet stdout: working, or errored?
                if err:
                    print_func(err, 'stderr')
                    return False
                continue
            if not chunk:
                break
            pending += chunk.decode(errors='replace')
            if pending.rstrip().endswith(PROMPTS):
                break
            if len(pending) > HOLDBACK:
                print_func(pending[:-HOLDBACK], 'stdout')
                pending = pending[-HOLDBACK:]

        body = strip_prompt(pending)
        if body:
            print_func(body, 'stdout')
        return True

    async def exec(self, code: str, print_func: Callable[[str, Literal['stdout', 'stderr']], None] = print_terminal) -> str | None:
        """Execute Forth code.

        @param code: Forth code to execute.
        @param print_func: Function to print output. It recieves argument for whether stdout or stderr is to be used.
        """
        if self._process is None:
            raise ValueError("GForth process not started - first call .start() method.")

        if self._process.returncode is not None:
            logger.info("GForth process exited earlier (code=%s); restarting.", self._process.returncode)
            await self.restart()

        logger.info("Executing Forth code: %s", code)
        retried = False
        try:
            for idx, cmd_bytes in enumerate(code.encode().splitlines()):
                cmd = cmd_bytes.decode()
                try:
                    successful = await self._exec_code_line(cmd, print_func)
                except (BrokenPipeError, ConnectionResetError, EOFError):
                    if idx == 0 and not retried:
                        retried = True
                        logger.warning("GForth pipe closed before command echoed; restarting once.")
                        await self.restart()
                        successful = await self._exec_code_line(cmd, print_func)
                    else:
                        raise
                except ValueError as exc:
                    # After an interrupt/signal, GForth may have died with EOF before echoing.
                    if idx == 0 and not retried and (
                        self._process.returncode is not None or str(exc).endswith("got: ")
                    ):
                        retried = True
                        logger.warning("GForth echo mismatch (%s); restarting once.", exc)
                        await self.restart()
                        successful = await self._exec_code_line(cmd, print_func)
                    else:
                        raise
                exit_code = self._process.returncode
                if exit_code is not None:
                    print_func(f"GForth process exited with code {exit_code}.", 'stderr')
                    sys.exit(exit_code)
                if not successful:
                    return None

            # get Forth stack contents
            stack_output = ''
            def print_stack(text: str, stream: Literal['stdout', 'stderr']):
                if stream == 'stdout':
                    nonlocal stack_output
                    stack_output += text
                else:
                    print_func(text, 'stderr')

            successful = await self._exec_code_line('.s', print_stack)
            return stack_output.lstrip() + ' ok' if successful and stack_output else None
        except (asyncio.CancelledError, KeyboardInterrupt):
            await self.interrupt()
            raise

    async def interrupt(self) -> str:
        """Sends Ctrl+C to GForth process, drains output, and restarts if it exited."""
        if self._process is None or self._process.returncode is not None:
            return ""
        if os.name == 'nt':
            await self.restart()
            return ""
        try:
            self._process.send_signal(signal.SIGINT)
        except ProcessLookupError:
            await self.restart()
            return ""
        stderr = ''.join([chunk.decode(errors='replace') async for chunk in read_chunks(self._process.stderr, self.chunk_size, timeout=self.output_timeout)])
        # Drain any buffered stdout left behind by the interrupted command so the next echo stays aligned.
        _ = [chunk async for chunk in read_chunks(self._process.stdout, self.chunk_size, timeout=self.output_timeout)]
        if self._process.returncode is not None:
            await self.restart()
        return stderr

#class IForth(IPythonKernel):  
class IForth(Kernel):
    """Jupyter kernel for Forth language."""
    implementation = "forth"
    implementation_version = __version__

    gforth = GForth()    # spawns subprocess: long-lived gforth interpreter
    
    def answer_text(self, text: str, stream: Literal["stdout", "stderr"]) -> None:
        """Send text response to Jupyter cell."""
        logger.info("Answering to Jupyter: %s", text)
        self.send_response(
            self.iopub_socket, "stream", {"name": stream, "text": text}
        )

    def answer_expression_value(self, expression_value: str) -> None:
        self.send_response(self.iopub_socket, "execute_result", {
            "execution_count": self.execution_count,
            "data": {
                "text/plain": expression_value,
            },
            "metadata": {}
        })

    @override
    async def do_execute(        # do_execute() can also be synchronous
        self,
        code: str,
        silent: bool,
        store_history: bool = True,
        user_expressions = None,
        allow_stdin = None,
        *,
        cell_meta = None,
        cell_id = None,
    ) -> dict[str, Any]:
        """Execute Forth code."""
        logger.info("do_execute (silent=%s): %s", silent, code)
        try:
            stack_output = await self.gforth.exec(code, self.answer_text)    # of the form: <2> 1 2  ok  (we should parse, <0> means no stack, so shouldn't respond)
        except (asyncio.CancelledError, KeyboardInterrupt):
            return {
                'status': 'error',
                'execution_count': self.execution_count,
                'ename': 'KeyboardInterrupt',
                'evalue': 'Interrupted',
                'traceback': [],
            }
        if stack_output is not None:
            self.answer_expression_value(stack_output)
        return {
            'status': 'ok', 
            'execution_count': self.execution_count,         # Jupyter's tracked cell count
            'payload': [], 
            'user_expressions': {}
        }

    # https://jupyter-client.readthedocs.io/en/latest/messaging.html#kernel-interrupt

    # BUG: doesnt seem to be called (the log message is not printed in `tail -F ~/.jupyter/forth_kernel.log`)
    @override
    def do_shutdown(self, restart: bool) -> dict[str, str | bool]:
        """Shutdown the kernel."""
        logger.info("do_shutdown (restart=%s)", restart)
        self.gforth.terminate()
        return {'status': 'ok', 'restart': restart}

if __name__ == '__main__':
    import doctest
    doctest.testmod()
