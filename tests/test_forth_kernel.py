"""Test the Forth jupyter kernel.

Run tests:
$ uv run --group test python tests/test_forth_kernel.py
"""
import asyncio
import sys
import unittest
import time
from unittest.mock import MagicMock

from forth_kernel.iforth import GForth, IForth, strip_prompt

try:
    import jupyter_kernel_test
except ImportError:
    jupyter_kernel_test = None

FAKE_GFORTH_SCRIPT = r"""
import sys, time
sys.stdout.write("Gforth 0.7.3, Copyright (C) 1995-2008 Free Software Foundation, Inc.\n")
sys.stdout.flush()
for raw in sys.stdin:
    line = raw.rstrip("\r\n")
    sys.stdout.write(line)
    sys.stdout.flush()
    if line == "SLEEP":
        time.sleep(10)
        sys.stdout.write(" ok\n")
    elif line == "CRASH":
        sys.exit(1)
    elif line == ".s":
        sys.stdout.write(" <2> 1 2  ok\n")
    else:
        sys.stdout.write(" ok\n")
    sys.stdout.flush()
"""


class FakeGForth(GForth):
    output_timeout = 0.2
    poll_interval = 0.1

    async def _spawn_process(self):
        return await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", FAKE_GFORTH_SCRIPT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )


class StripPromptTests(unittest.TestCase):
    def test_prompt_only(self):
        self.assertEqual(strip_prompt('  ok\n'), '')

    def test_keeps_trailing_newline_of_output(self):
        self.assertEqual(strip_prompt('\n67 \n ok\n'), '\n67 \n')

    def test_compiled_prompt(self):
        self.assertEqual(strip_prompt(': foo 1 ; compiled'), ': foo 1 ;')

    def test_no_prompt_is_unchanged(self):
        self.assertEqual(strip_prompt('no prompt here'), 'no prompt here')


class GForthInterruptTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovers_after_subprocess_exits_between_cells(self):
        gforth = FakeGForth()
        await gforth.start()
        try:
            # Simulate GForth exiting after an interrupt/signal before the next cell runs.
            gforth._process.kill()
            await gforth._process.wait()

            out = []
            result = await gforth.exec('1 2 3 .', lambda text, stream: out.append((stream, text)))
            self.assertEqual(result, '<2> 1 2 ok')
        finally:
            gforth.terminate()

    async def test_recovers_after_cancelled_exec(self):
        gforth = FakeGForth()
        await gforth.start()
        try:
            task = asyncio.create_task(gforth.exec('SLEEP', lambda text, stream: None))
            await asyncio.sleep(0.1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            result = await gforth.exec('1 2 3 .', lambda text, stream: None)
            self.assertEqual(result, '<2> 1 2 ok')
        finally:
            gforth.terminate()

    async def test_do_execute_handles_cancel_and_runs_next_cell(self):
        fake = FakeGForth()
        await fake.start()
        try:
            kernel = IForth.__new__(IForth)
            kernel.gforth = fake
            kernel.execution_count = 1
            kernel.answer_text = MagicMock()
            kernel.answer_expression_value = MagicMock()

            task = asyncio.create_task(kernel.do_execute('SLEEP', silent=False))
            await asyncio.sleep(0.1)
            task.cancel()
            reply = await task
            self.assertEqual(reply['status'], 'error')
            self.assertEqual(reply['ename'], 'KeyboardInterrupt')

            next_reply = await kernel.do_execute('1 2 3 .', silent=False)
            self.assertEqual(next_reply['status'], 'ok')
            kernel.answer_expression_value.assert_called_with('<2> 1 2 ok')
        finally:
            fake.terminate()


if jupyter_kernel_test is not None:
    class MyKernelTests(jupyter_kernel_test.KernelTests):
        kernel_name = "forth"
        language_name = "forth"
        file_extension = ".4th"

        code_hello_world = '." hello, world"'
        code_stderr = 'clearstack .'      # stack underflow error
        code_execute_result = [
            {'code': '1 2 3 .', 'result': '<2> 1 2 ok'},
        ]

        def setUp(self):
            self.flush_channels()

        def test_multiline_cell_is_prompt(self):
            """Regression: each line used to cost a full read timeout."""
            start = time.monotonic()
            reply, _ = self.execute_helper(code='1 .\n2 .\n3 .\n4 .\n5 .')
            self.assertEqual(reply['content']['status'], 'ok')
            self.assertLess(time.monotonic() - start, 5)

        def test_long_output_not_truncated(self):
            """Regression: output was cut off when it exceeded the read timeout."""
            _, msgs = self.execute_helper(code=': countup 200 0 do i . loop ; countup')
            out = ''.join(m['content']['text'] for m in msgs
                          if m['msg_type'] == 'stream'
                          and m['content']['name'] == 'stdout')
            self.assertIn('199', out)

if __name__ == "__main__":
    import unittest
    unittest.main()