"""Explicitly permitted host commands in an isolated candidate directory.

This is a local developer tool, not a hostile-code sandbox. Never inherit model
credentials. The legacy Docker execution path remains separate and unchanged.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid


OUTPUT_LIMIT = 64000


class WindowsJob:
    """Own descendants even when a command parent exits before its children."""
    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [('per_process', ctypes.c_longlong), ('per_job', ctypes.c_longlong),
                        ('flags', wintypes.DWORD), ('min_working', ctypes.c_size_t),
                        ('max_working', ctypes.c_size_t), ('active', wintypes.DWORD),
                        ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD),
                        ('scheduling', wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ('read_ops', 'write_ops', 'other_ops', 'read_bytes', 'write_bytes', 'other_bytes')]

        class Extended(ctypes.Structure):
            _fields_ = [('basic', Basic), ('io', IO), ('process_memory', ctypes.c_size_t),
                        ('job_memory', ctypes.c_size_t), ('peak_process', ctypes.c_size_t), ('peak_job', ctypes.c_size_t)]

        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        info = Extended()
        info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        process = self.kernel.OpenProcess(0x0101, False, pid)
        try:
            if not self.handle or not process or not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)) or not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise
        finally:
            if process:
                self.kernel.CloseHandle(process)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def command_argv(argv):
    if not isinstance(argv, list) or not 1 <= len(argv) <= 80:
        raise ValueError("命令必须是 1–80 项参数数组")
    if any(not isinstance(arg, str) or not arg or len(arg) > 4000 or '\x00' in arg for arg in argv):
        raise ValueError("命令参数无效")
    name = argv[0].lower()
    if name in ('python', 'python3', 'python.exe', sys.executable.lower()):
        return [sys.executable, *argv[1:]]
    if name in ('node', 'node.exe'):
        executable = shutil.which('node')
        if not executable:
            raise FileNotFoundError("本机缺少 Node.js")
        return [executable, *argv[1:]]
    if name in ('npm', 'npm.cmd'):
        executable = shutil.which('node')
        cli = Path(executable or '').parent / 'node_modules/npm/bin/npm-cli.js'
        if not executable or not cli.is_file():
            raise FileNotFoundError("本机缺少 npm CLI")
        return [executable, str(cli), *argv[1:]]
    raise ValueError("首批命令入口支持 python、node、npm；不执行 shell 字符串")


def command_environment():
    allowed = ('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP',
               'LANG', 'LC_ALL', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS')
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(PYTHONIOENCODING='utf-8', PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1',
               CI='1', NO_COLOR='1', npm_config_update_notifier='false')
    return env


class LocalCommandRunner:
    def __init__(self):
        self.processes = {}
        self.jobs = {}

    async def terminate(self, run_id):
        process = self.processes.get(run_id)
        if not process:
            return
        job = self.jobs.pop(run_id, None)
        if job:
            job.close()
            await process.wait()
            return
        if process.returncode is not None and os.name == 'nt':
            return
        if os.name == 'nt':
            killer = await asyncio.create_subprocess_exec(
                'taskkill', '/PID', str(process.pid), '/T', '/F',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW)
            await killer.wait()
        else:
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()

    async def execute(self, run_id, candidate, argv, timeout=60):
        if run_id in self.processes:
            raise RuntimeError("该工单已有在途命令")
        actual = command_argv(argv)
        candidate = Path(candidate).resolve(strict=True)
        timeout = max(1, min(300, int(timeout)))
        record = {'id': uuid.uuid4().hex, 'argv': argv, 'resolved_argv': actual,
                  'cwd': str(candidate), 'environment': 'host_filtered_no_credentials',
                  'timeout': timeout, 'status': 'running', 'output': '', 'truncated': False}
        started = time.monotonic()
        chunks, remaining = [], OUTPUT_LIMIT

        async def read(stream, label):
            nonlocal remaining
            while block := await stream.read(4096):
                kept = block[:remaining]
                remaining -= len(kept)
                if kept:
                    chunks.append((label, kept.decode('utf-8', errors='replace')))
                if len(kept) < len(block):
                    record['truncated'] = True

        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
        try:
            process = await asyncio.create_subprocess_exec(*actual, cwd=candidate,
                env=command_environment(), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, **options)
            self.processes[run_id] = process
            if os.name == 'nt':
                try:
                    self.jobs[run_id] = WindowsJob(process.pid)
                except OSError:
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
                    raise
            readers = [asyncio.create_task(read(process.stdout, 'stdout')),
                       asyncio.create_task(read(process.stderr, 'stderr'))]
            try:
                await asyncio.wait_for(process.wait(), timeout)
                record.update(exit_code=process.returncode,
                              status='passed' if process.returncode == 0 else 'failed')
            except asyncio.TimeoutError:
                await self.terminate(run_id)
                record.update(status='timed_out', exit_code=process.returncode)
            except asyncio.CancelledError:
                await self.terminate(run_id)
                record.update(status='interrupted', exit_code=process.returncode)
                raise
            finally:
                try:
                    await asyncio.wait_for(asyncio.gather(*readers), 3)
                except asyncio.TimeoutError:
                    await self.terminate(run_id)
                    record.update(status='failed', error='父进程退出后输出管道未关闭，已结束所属进程组')
                # End any descendants that kept no output handles open as well.
                await self.terminate(run_id)
        except OSError as exc:
            record.update(status='failed', error=str(exc), exit_code=None)
        finally:
            record.update(duration_ms=round((time.monotonic() - started) * 1000),
                          output=''.join(f'[{label}] {value}' for label, value in chunks))
            self.processes.pop(run_id, None)
        return record
